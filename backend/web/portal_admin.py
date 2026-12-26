from decimal import Decimal
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth.models import Group
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import (
    BooleanField, Case, CharField, DecimalField, Exists, F, Max, OuterRef, Prefetch,
    Q, Subquery, Sum, Value, When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Round
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.html import format_html, format_html_join

from . import models as m, visit_attendance
from . import work_lifecycle as lifecycle
from . import invoice_sources as sources
from .appointment_schedule import (
    ACTIVE_APPOINTMENT_STATUSES,
    OPEN_RESCHEDULE_STATUSES,
    SCHEDULE_TIME_FIELDS,
    duplicate_appointment_message,
    record_schedule_change,
)
from .inspection_state import FINALIZED_INTERNAL, inspection_status_label, is_finalized_internal
from .admin_columns import LIST_COLUMNS, amc_reference, format_money
from .admin_fields import UTCDateTimeAdminMixin
from .admin_labels import ADMIN_LABELS, staff_label
from .related_choices import DEPENDENCIES, dependent_form


if settings.STAFF_UNFOLD_ENABLED:
    from unfold.admin import ModelAdmin as StaffModelAdmin, checkbox as staff_checkbox
    from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
else:
    StaffModelAdmin = admin.ModelAdmin


# Paths lead from an operational record to its single regional account.
REGION_PATHS = {
    m.Region: ("pk",),
    m.EmployeeProfile: ("region",),
    m.CustomerCompany: ("region",),
    m.CustomerSite: ("region",),
    m.Equipment: ("company__region",),
    m.ServiceJob: ("region",),
    m.AMCContract: ("company__region",),
    m.AMCEquipmentCoverage: ("contract__company__region",),
    m.JobEquipment: ("job__region",),
    m.Invoice: ("region",),
    m.InvoiceLine: ("invoice__region",),
    m.Payment: ("invoice__region",),
    m.CreditNote: ("invoice__region",),
    m.Quotation: ("region",),
    m.QuotationLine: ("quotation__region",),
    m.ReminderPolicy: ("region",),
    m.DocumentNumberSequence: ("region",),
    m.CustomerApprover: ("company__region",),
    m.RentalItem: ("region",),
    m.RentalOrder: ("region",),
    m.RentalOrderLine: ("order__region",),
    m.RescheduleRequest: ("appointment__job_equipment__job__region",),
    m.ReminderOccurrence: ("policy__region",),
    m.InspectionFinding: ("report__job_equipment__job__region",),
    m.CompletionWorkItem: ("card__job_equipment__job__region",),
    m.InternalPurchaseReportLine: ("report__job_equipment__job__region",),
    m.AMCMonthlySummary: ("contract__company__region",),
    m.Notification: ("recipient__customer_company__region", "recipient__employee__region"),
    m.NotificationDelivery: (
        "notification__recipient__customer_company__region",
        "notification__recipient__employee__region",
    ),
    m.User: ("customer_company__region", "employee__region", "service_access__company__region"),
}
for model in (
    m.InspectionReport,
    m.JobCompletionCard,
    m.ServiceAppointment,
    m.JobAssignment,
    m.ServiceUpdate,
    m.ServiceAttachment,
    m.PendingServiceCharge,
    m.InternalPurchaseReport,
):
    REGION_PATHS[model] = ("job_equipment__job__region",)
report_paths = (
    "inspection_report__job_equipment__job__region",
    "completion_card__job_equipment__job__region",
)
REGION_PATHS[m.GeneratedDocument] = (
    *report_paths,
    "invoice__region",
    "quotation__region",
    "internal_purchase_report__job_equipment__job__region",
)
REGION_PATHS[m.DocumentApproval] = (*report_paths, "quotation__region")
REGION_PATHS[m.EmailApprovalSubmission] = tuple("source_document__" + path for path in report_paths)
REGION_PATHS[m.QuoteEmailRequest] = ("document__quotation__region",)

TECHNICIAN_PATHS = {
    m.EmployeeProfile: "user",
    m.ServiceJob: "machines__assigned_technician__user",
    m.JobEquipment: "assigned_technician__user",
    m.ServiceAppointment: "technician__user",
    m.InspectionReport: "technician__user",
    m.JobCompletionCard: "technician__user",
    m.JobAssignment: "technician__user",
    m.ServiceUpdate: "job_equipment__assigned_technician__user",
    m.ServiceAttachment: "job_equipment__assigned_technician__user",
    m.InspectionFinding: "report__technician__user",
    m.CompletionWorkItem: "card__technician__user",
    m.InternalPurchaseReport: "technician__user",
    m.InternalPurchaseReportLine: "report__technician__user",
}


def scoped(queryset, user):
    if user.is_superuser or queryset.model is m.EquipmentType:
        return queryset
    employee = getattr(user, "employee", None)
    if not employee:
        return queryset.none()
    model = queryset.model
    if not employee.global_scope:
        paths = REGION_PATHS.get(model, ())
        if not paths:
            return queryset.none()
        where = Q()
        for path in paths:
            where |= Q(**{path: employee.region_id})
        queryset = queryset.filter(where).distinct()
    if user.groups.filter(name="Technician").exists():
        if model in TECHNICIAN_PATHS:
            queryset = queryset.filter(**{TECHNICIAN_PATHS[model]: user.pk}).distinct()
        elif model in (m.DocumentApproval, m.GeneratedDocument):
            return queryset.filter(
                Q(inspection_report__technician__user=user)
                | Q(completion_card__technician__user=user)
            ).distinct()
        elif model in (m.Notification, m.NotificationDelivery):
            prefix = "notification__" if model == m.NotificationDelivery else ""
            return queryset.filter(**{prefix + "recipient": user})
        elif model == m.User:
            return queryset.filter(pk=user.pk)
    return queryset


def can_view_amc_reference(user):
    return all(
        user.has_perm(f"web.view_{model}") or user.has_perm(f"web.change_{model}")
        for model in ("amccontract", "amcequipmentcoverage")
    )


def can_view_visits(user):
    return user.has_perm("web.view_serviceappointment") or user.has_perm("web.change_serviceappointment")


def with_first_open_visit(rows, user, **relation):
    """Show an actual open booking, never a requested or completed date."""
    if not can_view_visits(user):
        return rows
    visits = scoped(m.ServiceAppointment.objects.all(), user).filter(
        job_equipment__in=scoped(m.JobEquipment.objects.all(), user).order_by().values("pk"),
        status__in=ACTIVE_APPOINTMENT_STATUSES,
        actual_end__isnull=True,
        **relation,
    ).order_by("scheduled_start", "pk")
    return rows.annotate(_first_open_visit=Subquery(visits.values("scheduled_start")[:1]))


@admin.display(description="First open visit", ordering="_first_open_visit")
def first_open_visit(row):
    return row._first_open_visit


class SuperuserManagement:
    # Staff cannot grant themselves privileges by editing users or groups.
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_change_permission = has_view_permission
    has_delete_permission = has_view_permission

    def has_add_permission(self, request):
        return request.user.is_superuser


class ScopedAdmin(UTCDateTimeAdminMixin, StaffModelAdmin):
    job_reference_fields = ()

    if settings.STAFF_UNFOLD_ENABLED:
        @admin.display(description=StaffModelAdmin.action_checkbox.short_description)
        def action_checkbox(self, obj):
            # Preserve the record-specific accessible labels of Django admin.
            return staff_checkbox.render(
                ACTION_CHECKBOX_NAME, str(obj.pk),
                attrs={"aria-label": f"Select this object for an action - {obj}"},
            )

    upload_labels = {
        (m.Equipment, "photo"): "Equipment photo",
        (m.AMCContract, "contract_file"): "AMC contract file",
        (m.ServiceJob, "request_photo"): "Service request photo",
    }

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if settings.STAFF_UNFOLD_ENABLED and field is not None and isinstance(
            field.widget, RelatedFieldWidgetWrapper
        ):
            # Existing dependent-choice and completion-source scripts expect
            # these related links in the same wrapper as the select.
            field.widget.template_name = "admin/widgets/related_widget_wrapper.html"
        label = self.upload_labels.get((self.model, db_field.name))
        if label and field is not None:
            # Keep the fieldset legend and Django's existing file/clear controls.
            field.widget.attrs.setdefault("aria-label", label)
        return field

    def get_search_fields(self, request):
        fields = super().get_search_fields(request)
        return (*fields, "admin_job_reference") if self.job_reference_fields else fields

    def get_search_results(self, request, queryset, search_term):
        if search_term and self.job_reference_fields:
            job_id, suffix = self.job_reference_fields
            queryset = queryset.annotate(
                admin_job_reference=Concat(Cast(job_id, CharField()), suffix)
            )
        return super().get_search_results(request, queryset, search_term)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        if (
            response.status_code == 200 and self.model is not m.EquipmentType
            and not request.user.is_superuser and not getattr(request.user, "employee", None)
        ):
            self.message_user(
                request, "Your staff account needs an employee profile to list operational records. "
                "Ask an administrator to complete your setup.", level=messages.WARNING
            )
        return response

    def get_form(self, request, obj=None, change=False, **kwargs):
        base = super().get_form(request, obj, change=change, **kwargs)
        if self.model in DEPENDENCIES:
            return dependent_form(base, self.model, request)
        return base

    def get_queryset(self, request):
        rows = scoped(super().get_queryset(request), request.user)
        if self.model in ADMIN_LABELS:
            related_fields, _ = ADMIN_LABELS[self.model]
            if related_fields:
                return rows.select_related(*related_fields)
        return rows

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj is not None:
            context["subtitle"] = staff_label(obj)
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        if self.model in LIST_COLUMNS:
            columns = (
                *LIST_COLUMNS[self.model],
                *(field for field in columns if field not in ("__str__", "record_label", "id")),
            )
        elif self.model in ADMIN_LABELS:
            columns = tuple(
                "record_label" if column in ("__str__", "id") else column
                for column in columns
            )
        # Operational context must not expose contracts/appointments to roles
        # that lack the corresponding read or change permission.
        hidden = set()
        if not can_view_amc_reference(request.user):
            hidden.update(("amc_reference", "original_amc_due_date"))
        if not can_view_visits(request.user):
            hidden.add("first_open_visit")
        return tuple(
            field for field in columns if getattr(field, "__name__", field) not in hidden
        )

    @admin.display(description="Record")
    def record_label(self, obj):
        _, label = ADMIN_LABELS[self.model]
        return label(obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        model = db_field.remote_field.model
        rows = kwargs.get("queryset", model._default_manager.all())
        kwargs["queryset"] = scoped(rows, request.user)
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if model in ADMIN_LABELS and type(field) is forms.ModelChoiceField:
            related_fields, label = ADMIN_LABELS[model]
            if related_fields:
                field.queryset = field.queryset.select_related(*related_fields)
            field.label_from_instance = label
        return field

    def has_add_permission(self, request):
        employee = getattr(request.user, "employee", None)
        has_scope = request.user.is_superuser or (
            employee
            and (employee.global_scope or (self.model in REGION_PATHS and self.model != m.Region))
        )
        return bool(has_scope and super().has_add_permission(request))

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if getattr(self.model, "created_by", None):
            fields.append("created_by")
        return fields

    def save_model(self, request, obj, form, change):
        if not change and hasattr(obj, "created_by_id"):
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
        from .staff_events import admin_saved
        admin_saved(request.user, obj, change, form.changed_data)


class ReadOnlyAdmin(ScopedAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class GeneratedDocumentAdmin(ReadOnlyAdmin):
    list_filter = ("template__document_type", "status", "visibility", "generated_at")


class NotificationReadFilter(admin.SimpleListFilter):
    title = "Read status"
    parameter_name = "read_status"

    def lookups(self, request, model_admin):
        return (("unread", "Unread"), ("read", "Read"))

    def queryset(self, request, queryset):
        if self.value() in ("read", "unread"):
            return queryset.filter(read_at__isnull=self.value() == "unread")
        return queryset


class NotificationAdmin(ReadOnlyAdmin):
    def get_queryset(self, request):
        # Keep the existing superuser audit view separate from personal inboxes.
        rows = super().get_queryset(request)
        return rows if request.user.is_superuser else rows.exclude(event_key__startswith="staff:")

    list_display = ("title", "recipient", "event_type", "read_status", "created_at")
    list_filter = (NotificationReadFilter, "event_type", "created_at")
    search_fields = ("title", "recipient__email")

    @admin.display(description="Read status", ordering="read_at")
    def read_status(self, obj):
        return "Read" if obj.read_at else "Unread"


class EmployeeUserSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, **kwargs):
        option = super().create_option(name, value, label, selected, index, **kwargs)
        user = getattr(value, "instance", None)
        if user is None:
            return option
        profile = getattr(user, "employee", None)
        if user.pk == self.current_user_id:
            status = "Current profile"
        elif profile:
            status = f"Already linked to {profile.employee_id}"
            option["attrs"]["disabled"] = True
        else:
            status = "No employee profile"
        if not user.is_active:
            status += " (inactive)"
        option["label"] = f"{label} — {status}"
        return option


class EmployeeProfileForm(forms.ModelForm):
    class Meta:
        model = m.EmployeeProfile
        fields = "__all__"
        widgets = {"user": EmployeeUserSelect}
        help_texts = {"user": "Staff without a profile appear first. Already linked users cannot be selected."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["user"]
        getattr(field.widget, "widget", field.widget).current_user_id = self.instance.user_id
        field.queryset = field.queryset.select_related("employee").filter(
            Q(is_staff=True) | Q(employee__isnull=False) | Q(pk=self.instance.user_id)
        ).order_by(
            Case(When(employee__isnull=True, then=0), default=1), "-is_active", "email"
        )

    def clean_user(self):
        user = self.cleaned_data["user"]
        if user.pk != self.instance.user_id and hasattr(user, "employee"):
            raise forms.ValidationError("This user already has an employee profile.")
        return user


class EmployeeAdmin(SuperuserManagement, ScopedAdmin):
    form = EmployeeProfileForm


class WorkflowAdmin(ScopedAdmin):
    tasks = ()
    readonly_fields = ("staff_actions",)
    list_display = ("__str__", "staff_actions")

    def action_column(self, request):
        # Form construction and rendering must see the same readonly callable.
        columns = request.__dict__.setdefault("_portal_action_columns", {})
        if self not in columns:
            @admin.display(description="Operations")
            def staff_actions(obj):
                return self.staff_actions(request, obj)

            columns[self] = staff_actions
        return columns[self]

    def get_list_display(self, request):
        return tuple(
            self.action_column(request) if field == "staff_actions" else field
            for field in super().get_list_display(request)
        )

    def get_readonly_fields(self, request, obj=None):
        return tuple(
            self.action_column(request) if field == "staff_actions" else field
            for field in super().get_readonly_fields(request, obj)
        )

    def staff_actions(self, request, obj):
        from .staff_forms import task_available

        if not obj or not obj.pk:
            return ""
        def available_links():
            for key, label in self.tasks:
                if task_available(request.user, key, obj):
                    for link in self.task_links(request, obj, key, label):
                        yield key, link

        return format_html_join(
            " · ", "{}", ((link,) for link in self.action_links(request, obj, available_links()))
        )

    def task_links(self, request, obj, key, label):
        yield format_html(
            '<a href="{}">{}</a>', reverse("portal-workflow", args=(key, obj.pk)), label
        )

    def action_links(self, request, obj, links):
        return (link for _, link in links)


def with_inspection_replacement(queryset, user):
    visible_reports = scoped(m.InspectionReport.objects.all(), user)
    return queryset.select_related("next_version").annotate(
        can_view_replacement=Exists(
            visible_reports.filter(previous_version_id=OuterRef("pk"))
        )
    )


def inspection_replacement_notice(report, *, signing_link=True):
    if (
        report.status != m.DocumentStatus.PENDING
        or report.purpose != m.InspectionReport.Purpose.CUSTOMER
    ):
        return None

    replacement = getattr(report, "next_version", None)
    if (
        replacement is None
        or replacement.job_equipment_id != report.job_equipment_id
        or replacement.purpose != m.InspectionReport.Purpose.CUSTOMER
        or replacement.status == m.DocumentStatus.DRAFT
    ):
        return None

    if not report.can_view_replacement:
        return "A newer inspection report replaces this one."

    if replacement.status == m.DocumentStatus.PENDING and signing_link:
        url = reverse("portal-workflow", args=("inspection-tablet", replacement.pk))
        label = "open v{} for signing".format(replacement.version)
    else:
        url = reverse("admin:web_inspectionreport_change", args=(replacement.pk,))
        label = (
            "view approved report"
            if replacement.status == m.DocumentStatus.APPROVED
            else "view replacement report"
        )

    return format_html(
        'Replaced by v{} — <a href="{}">{}</a>.',
        replacement.version,
        url,
        label,
    )


class ReportAdmin(WorkflowAdmin):
    job_reference_fields = ("job_equipment__job_id", "job_equipment__suffix")
    search_fields = ("job_equipment__equipment__serial_number", "technician__user__email",
                     "job_equipment__job__company__name", "job_equipment__job__site__name")
    list_filter = ("status",)

    kind = "inspection"

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        if not request.user.is_superuser and request.user.groups.filter(name="Technician").exists():
            profile = getattr(request.user, "employee", None)
            if profile is not None:
                initial["technician"] = profile.pk
        return initial

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(
            "technician", "assignment", "job_equipment"
        )
        if self.kind == "inspection":
            return with_inspection_replacement(queryset, request.user)
        return queryset

    def action_links(self, request, obj, links):
        from .staff_forms import task_available

        notice = None
        if self.kind == "inspection":
            replacement = getattr(obj, "next_version", None)
            notice = inspection_replacement_notice(
                obj, signing_link=bool(
                    replacement and obj.can_view_replacement
                    and task_available(request.user, "inspection-tablet", replacement)
                )
            )
        if notice:
            yield notice
        for key, link in links:
            if not notice or key not in ("inspection-tablet", "inspection-sign", "inspection-revision"):
                yield link

    @property
    def tasks(self):
        return (
            (self.kind + "-submit", "Submit for approval"),
            (self.kind + "-sign", "Record technician signature"),
            (self.kind + "-tablet", "Record on-site approval"),
            (self.kind + "-publish", "Generate PDF"),
        )

    def get_readonly_fields(self, request, obj=None):
        base = super().get_readonly_fields(request, obj)
        if obj and obj.status != "draft":
            return [*base, *(f.name for f in self.model._meta.fields if f.editable)]
        return [*base, "status", "finalized_at", "submitted_at"]

    def has_delete_permission(self, request, obj=None):
        return bool(obj and obj.status == "draft" and super().has_delete_permission(request, obj))


class InspectionStatusFilter(admin.SimpleListFilter):
    title = "status"
    parameter_name = "status__exact"

    def lookups(self, request, model_admin):
        return (*m.DocumentStatus.choices, ("finalized", "Finalized"))

    def queryset(self, request, queryset):
        status = self.value()
        if status == "finalized":
            return queryset.filter(FINALIZED_INTERNAL)
        if status == m.DocumentStatus.DRAFT:
            return queryset.filter(status=status).exclude(FINALIZED_INTERNAL)
        if status in m.DocumentStatus.values:
            return queryset.filter(status=status)
        return queryset


class InspectionAdmin(ReportAdmin):
    list_display = (
        "inspection_reference", "purpose", "inspection_status", "job_company",
        "job_site", "equipment_name", "staff_actions",
    )

    @admin.display(description="Report", ordering="job_equipment__job_id")
    def inspection_reference(self, obj):
        return f"{obj.job_equipment.reference} · v{obj.version}"

    @admin.display(description="Company", ordering="job_equipment__job__company__name")
    def job_company(self, obj):
        return obj.job_equipment.job.company.name

    @admin.display(description="Job site", ordering="job_equipment__job__site__name")
    def job_site(self, obj):
        return obj.job_equipment.job.site.name

    @admin.display(description="Equipment", ordering="job_equipment__equipment__serial_number")
    def equipment_name(self, obj):
        return str(obj.job_equipment.equipment)

    list_filter = (InspectionStatusFilter,)

    @property
    def tasks(self):
        return (
            *super().tasks,
            ("inspection-finalize", "Finalize internal report"),
            ("inspection-revision", "Create revision"),
        )

    def has_change_permission(self, request, obj=None):
        return (
            (obj is None or not is_finalized_internal(obj))
            and super().has_change_permission(request, obj)
        )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not is_finalized_internal(obj)

    @admin.display(description="Status")
    def inspection_status(self, obj):
        return inspection_status_label(obj)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and is_finalized_internal(obj):
            return (*fields, "inspection_status")
        return fields

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj is not None and is_finalized_internal(obj):
            return [field for field in fields if field != "status"]
        return fields

    def reject_finalized_edit(self, obj):
        # Lock the row while it is still draft so finalization cannot race this edit.
        current = m.InspectionReport.objects.select_for_update().only(
            "purpose", "status", "finalized_at",
        ).get(pk=obj.pk)
        if is_finalized_internal(current):
            raise PermissionDenied("Finalized internal reinspections are read-only.")

    def save_model(self, request, obj, form, change):
        if change:
            self.reject_finalized_edit(obj)
        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        self.reject_finalized_edit(obj)
        super().delete_model(request, obj)


from .draft_items import CompletionTools, WorkForm, checked_form


class CompletionAdmin(CompletionTools, ReportAdmin):
    kind = "completion"


class CommercialAdmin(WorkflowAdmin):
    def get_readonly_fields(self, request, obj=None):
        base = super().get_readonly_fields(request, obj)
        if obj and obj.status != "draft":
            return [*base, *(f.name for f in self.model._meta.fields if f.editable)]
        return [*base, "status", "billing_snapshot", "subtotal", "total", "discount", "tax_amount"]

    def has_delete_permission(self, request, obj=None):
        return bool(obj and obj.status == "draft" and super().has_delete_permission(request, obj))


class QuotationInspectionSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        if value:
            option["attrs"]["data-job-equipment-id"] = value.instance.job_equipment_id
        return option


class QuotationInspectionChoiceField(forms.ModelChoiceField):
    widget = QuotationInspectionSelect

    def label_from_instance(self, report):
        return staff_label(report)


class QuotationHistoryFilter(admin.SimpleListFilter):
    title = "Versions"
    parameter_name = "versions"

    def lookups(self, request, model_admin):
        return (("all", "All versions"),)

    def choices(self, changelist):
        for choice in super().choices(changelist):
            if choice["display"] == "All":
                choice["display"] = "Current"
            yield choice

    def queryset(self, request, queryset):
        if self.value() == "all":
            return queryset
        newer = m.Quotation.objects.filter(
            job_equipment_id=OuterRef("job_equipment_id"), version__gt=OuterRef("version"),
        )
        # A sent quotation stays operational until a new issue.
        return queryset.filter(
            ~Exists(newer) | (Q(status="sent") & ~Exists(newer.exclude(status="draft")))
        )


class QuoteAdmin(CommercialAdmin):
    job_reference_fields = ("job_equipment__job_id", "job_equipment__suffix")
    search_fields = ("number", "job_equipment__job__company__name")
    list_filter = (QuotationHistoryFilter, "status")

    def action_links(self, request, obj, links):
        newer = m.Quotation.objects.filter(
            job_equipment_id=obj.job_equipment_id, version__gt=obj.version,
        )
        latest = scoped(newer, request.user).order_by("-version").first()
        if latest is not None:
            yield format_html('<a href="{}">Open v{}</a>',
                              reverse("admin:web_quotation_change", args=[latest.pk]), latest.version)
        if latest is not None or obj.previous_version_id:
            yield format_html('<a href="{}?versions=all&amp;job_equipment__id__exact={}">View history</a>',
                              reverse("admin:web_quotation_changelist"), obj.job_equipment_id)
        if request.user.has_perm("web.view_generateddocument"):
            document = scoped(obj.pdfs.filter(
                status="ready", visibility="customer", published_at__isnull=False,
            ).exclude(file=""), request.user).order_by("-published_at", "-pk").first()
            if document:
                yield format_html('<a href="{}">Download PDF</a>',
                                  reverse("portal-staff-file", args=["pdf", document.pk, "file"]))
        yield from (
            link for key, link in links
            if not (key == "quotation-revision" and latest is not None)
        )

    tasks = (
        ("quotation-revision", "Create revision"),
        ("quotation-issue", "Issue quotation and generate PDF"),
        ("quotation-publish", "Generate quotation PDF"),
        ("quotation-reply", "Verify acceptance by email"),
    )

    class Media:
        js = ("web/quotation-inspections.js",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "inspection_report":
            kwargs["form_class"] = QuotationInspectionChoiceField
            kwargs["queryset"] = (
                m.InspectionReport.objects.filter(
                    purpose=m.InspectionReport.Purpose.CUSTOMER,
                    status__in=(m.DocumentStatus.APPROVED, m.DocumentStatus.SUPERSEDED),
                )
                .select_related(*ADMIN_LABELS[m.InspectionReport][0])
                .order_by("status", "-version", "-pk")
            )

        return super().formfield_for_foreignkey(db_field, request, **kwargs)


PAYMENT_STATUS_LABELS = {
    "unpaid": "Unpaid",
    "partially_paid": "Partially paid",
    "paid": "Paid",
    "not_payable": "Not payable",
}


class InvoicePaymentStatusFilter(admin.SimpleListFilter):
    title = "Payment status"
    parameter_name = "payment_status"

    def lookups(self, request, model_admin):
        return tuple(PAYMENT_STATUS_LABELS.items())

    def queryset(self, request, queryset):
        if self.value() in PAYMENT_STATUS_LABELS:
            return queryset.filter(_ledger_payment_status=self.value())
        return queryset


class InvoiceOverdueFilter(admin.SimpleListFilter):
    title = "Overdue"
    parameter_name = "overdue"

    def lookups(self, request, model_admin):
        return (("yes", "Overdue"), ("no", "Not overdue"))

    def queryset(self, request, queryset):
        if self.value() in ("yes", "no"):
            return queryset.filter(_ledger_overdue=self.value() == "yes")
        return queryset


class InvoiceHeaderForm(forms.ModelForm):
    def clean(self):
        cleaned = super().clean()
        if self.instance.pk:
            m.Invoice.objects.select_for_update().get(pk=self.instance.pk)
        return cleaned


class InvoiceAdmin(CommercialAdmin):
    form = InvoiceHeaderForm
    search_fields = ("number", "company__name", "job__id__exact")
    list_filter = ("status", InvoicePaymentStatusFilter, InvoiceOverdueFilter)

    tasks = (
        ("invoice-import-quotation", "Import approved quotation lines"),
        ("invoice-remove-quotation", "Remove imported quotation lines"),
        ("invoice-add-charges", "Add from pending charge"),
        ("invoice-remove-charges", "Remove pending charge lines"),
        ("invoice-discard", "Discard draft invoice"),
        ("invoice-issue", "Issue invoice"),
        ("invoice-publish", "Generate PDF"),
        ("invoice-pay", "Record payment"),
        ("invoice-credit", "Issue credit note"),
        ("invoice-void", "Void invoice"),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.status == "draft" and (
            request.user.has_perm("web.view_invoiceline") or request.user.has_perm("web.change_invoiceline")
        ):
            return (*fields, "draft_review")
        return fields

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj and obj.status == "draft" and "draft_review" in fields:
            # Stored amounts are finalised only when issuing. Show the live
            # draft review, rather than misleading zero-valued header amounts.
            return [field for field in fields if field not in ("subtotal", "discount", "tax_amount", "total")]
        return fields

    @admin.display(description="Draft invoice review")
    def draft_review(self, obj):
        lines = list(obj.lines.select_related("quotation_line__quotation", "job_equipment"))
        if not lines:
            return "No invoice lines added yet."
        details = format_html_join(
            "", '<li><a href="{}">{}</a> · {} · {} · {} × {} = {}</li>',
            ((reverse("admin:web_invoiceline_change", args=[line.pk]), line.description,
              line.job_equipment.reference if line.job_equipment_id else "Job-level charge",
              line.quotation_line.quotation if line.quotation_line_id else "Manual / pending charge",
              line.quantity, format_money(line.unit_price), format_money(line.line_total))
             for line in lines),
        )
        try:
            discount, tax, manual = sources.source_amounts(lines)
        except ValidationError as exc:
            return format_html("<ul>{}</ul><p>{}</p>", details, " ".join(exc.messages))
        subtotal = sum((line.line_total for line in lines), Decimal("0"))
        return format_html(
            "<ul>{}</ul><p>Subtotal: {} {} · Approved discount: {} · Approved tax: {}"
            " · Draft total: {}<br>Non-quotation subtotal: {}. Any additional"
            " discount/tax for non-quotation lines is entered at issue.</p>",
            details, obj.currency, format_money(subtotal), format_money(discount),
            format_money(tax), format_money(subtotal - discount + tax), format_money(manual),
        )

    def get_queryset(self, request):
        rows = super().get_queryset(request)
        money = DecimalField(max_digits=16, decimal_places=2)
        zero = Value(Decimal("0.00"), output_field=money)

        def sum_for_invoice(model, **filters):
            # Separate aggregates avoid multiplying the amounts when an invoice
            # has both multiple payments and multiple credit notes.
            totals = (model.objects.filter(invoice_id=OuterRef("pk"), **filters)
                      .order_by().values("invoice_id").annotate(amount_sum=Sum("amount"))
                      .values("amount_sum"))
            return Coalesce(Subquery(totals, output_field=money), zero, output_field=money)

        rows = rows.annotate(
            _ledger_paid=sum_for_invoice(m.Payment, status=m.Payment.Status.POSTED),
            _ledger_credited=sum_for_invoice(m.CreditNote),
        ).annotate(
            _ledger_balance=Case(
                When(status=m.Invoice.Status.VOID, then=zero),
                # Round to currency precision before comparison on SQLite as well as PostgreSQL.
                default=Round(F("total") - F("_ledger_paid") - F("_ledger_credited"),
                              precision=2, output_field=money),
                output_field=money,
            ),
        ).annotate(
            _ledger_payment_status=Case(
                When(~Q(status=m.Invoice.Status.ISSUED), then=Value("not_payable")),
                When(_ledger_balance__lte=Decimal("0.00"), then=Value("paid")),
                When(_ledger_paid__gt=Decimal("0.00"), then=Value("partially_paid")),
                default=Value("unpaid"), output_field=CharField(),
            ),
        )

        # Match Invoice.is_overdue: due dates use each invoice region's local day.
        now = timezone.now()
        due = Q(pk__in=[])
        for tz in m.Region.objects.order_by().values_list("timezone", flat=True).distinct():
            due |= Q(region__timezone=tz, due_date__lt=timezone.localdate(now, timezone=ZoneInfo(tz)))
        return rows.annotate(
            _ledger_overdue=Case(
                When(due & Q(status=m.Invoice.Status.ISSUED, _ledger_balance__gt=Decimal("0.00")),
                     then=Value(True)),
                default=Value(False), output_field=BooleanField(),
            ),
        )

    @admin.display(description="Payment status", ordering="_ledger_payment_status")
    def payment_status(self, obj):
        return PAYMENT_STATUS_LABELS[obj._ledger_payment_status]

    @admin.display(description="Due date", ordering="due_date")
    def due_date_display(self, obj):
        day = formats.date_format(obj.due_date, "DATE_FORMAT")
        # Keep the indication in the date cell to avoid another wide column.
        return format_html("{}<br><strong>Overdue</strong>", day) if obj._ledger_overdue else day

    @admin.display(description="Paid amount", ordering="_ledger_paid")
    def paid_amount(self, obj):
        return format_money(obj._ledger_paid)

    @admin.display(description="Credited amount", ordering="_ledger_credited")
    def credited_amount(self, obj):
        return format_money(obj._ledger_credited)

    @admin.display(description="Pending amount", ordering="_ledger_balance")
    def pending_amount(self, obj):
        if obj.status == m.Invoice.Status.DRAFT:
            return None
        return format_money(obj._ledger_balance)


class CommercialLineForm(forms.ModelForm):
    line_total = forms.DecimalField(
        max_digits=16, decimal_places=2, required=False, disabled=True,
        widget=forms.TextInput(attrs={"data-line-total": "true", "aria-live": "polite"}),
    )

    class Media:
        js = ("web/commercial-line-total.js",)

    def clean(self):
        cleaned = super().clean()
        quantity = cleaned.get("quantity")
        unit_price = cleaned.get("unit_price")
        if quantity is not None and unit_price is not None:
            total = m.calculate_line_total(quantity, unit_price)
            try:
                self.fields["line_total"].run_validators(total)
            except ValidationError as exc:
                self.add_error("line_total", exc)
            else:
                cleaned["line_total"] = total
        return cleaned


class DisplayOrderParentSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs,
        )
        if value:
            latest = value.instance.latest_display_order
            option["attrs"]["data-next-display-order"] = (latest or 0) + 1
        return option


class ChildOfDraftAdmin(ScopedAdmin):
    auto_order_relations = {
        m.InspectionFinding: "findings",
        m.QuotationLine: "lines",
    }

    def get_form(self, request, obj=None, change=False, **kwargs):
        base = super().get_form(request, obj, change=change, **kwargs)
        if self.model in (m.CompletionWorkItem, m.QuotationLine):
            base = checked_form(base, request)
        if obj is not None or self.model not in self.auto_order_relations:
            return base
        parent_name = self.parents[self.model]

        class AutoOrderForm(base):
            class Media:
                js = ("web/display-order.js",)

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if "display_order" in self.fields:
                    field = self.fields["display_order"]
                    field.required = False
                    if not self.is_bound:
                        self.initial["display_order"] = None
                    field.widget.attrs.update({
                        "data-order-parent": parent_name,
                        "data-order-automatic": (
                            "yes" if not self.is_bound or self.data.get("auto_display_order") == "1"
                            or not self.data.get("display_order") else "no"
                        ),
                        "placeholder": "Automatic",
                    })
                    field.help_text = "Uses the next available order unless you enter a number."

            def clean_display_order(self):
                value = self.cleaned_data["display_order"]
                self.auto_display_order = value is None or self.data.get("auto_display_order") == "1"
                return 0 if value is None else value

        return AutoOrderForm

    parents = {
        m.CompletionWorkItem: "card",
        m.InspectionFinding: "report",
        m.InvoiceLine: "invoice",
        m.QuotationLine: "quotation",
    }

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == self.parents[self.model]:
            kwargs["queryset"] = self.draft_parents(db_field.remote_field.model)
            relation = self.auto_order_relations.get(self.model)
            if relation:
                kwargs["queryset"] = kwargs["queryset"].annotate(
                    latest_display_order=Max(f"{relation}__display_order"),
                )
                kwargs["widget"] = DisplayOrderParentSelect
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def draft_parents(self, model):
        return model.objects.filter(status=m.DocumentStatus.DRAFT)

    def parent_is_draft(self, obj):
        return getattr(obj, self.parents[self.model]).status == m.DocumentStatus.DRAFT

    def has_change_permission(self, request, obj=None):
        return (
            not obj or self.parent_is_draft(obj)
        ) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return bool(
            obj
            and self.parent_is_draft(obj)
            and super().has_delete_permission(request, obj)
        )

    def save_model(self, request, obj, form, change):
        field = self.parents[self.model]
        parent = getattr(obj, field)
        self.lock_draft_parents(type(parent), self.parent_ids(obj, parent.pk, change))
        if not change and self.model in self.auto_order_relations and getattr(form, "auto_display_order", False):
            latest = self.model.objects.filter(**{field: parent}).aggregate(
                latest=Max("display_order"),
            )["latest"]
            obj.display_order = (latest or 0) + 1
        super().save_model(request, obj, form, change)

    def parent_ids(self, obj, parent_id, change):
        return {parent_id}

    def lock_draft_parents(self, model, parent_ids):
        draft_ids = set(self.draft_parents(model).select_for_update().filter(
            pk__in=parent_ids,
        ).order_by("pk").values_list("pk", flat=True))
        if draft_ids != parent_ids:
            raise PermissionDenied("Only draft documents accept line changes.")


class InspectionFindingAdmin(ChildOfDraftAdmin):
    def draft_parents(self, model):
        return super().draft_parents(model).exclude(FINALIZED_INTERNAL)

    def parent_is_draft(self, obj):
        return super().parent_is_draft(obj) and not is_finalized_internal(obj.report)

    def parent_ids(self, obj, parent_id, change):
        parent_ids = super().parent_ids(obj, parent_id, change)
        if change:
            saved_report_id = m.InspectionFinding.objects.select_for_update().values_list(
                "report_id", flat=True,
            ).get(pk=obj.pk)
            parent_ids.add(saved_report_id)
        return parent_ids

    def delete_model(self, request, obj):
        self.lock_draft_parents(m.InspectionReport, self.parent_ids(obj, obj.report_id, change=True))
        super().delete_model(request, obj)


class CommercialLineAdmin(ChildOfDraftAdmin):
    form = CommercialLineForm


class CommercialDocumentFilter(admin.RelatedOnlyFieldListFilter):
    def field_choices(self, field, request, model_admin):
        # Only include documents represented in the user's scoped line queryset.
        ids = model_admin.get_queryset(request).order_by().values_list(
            f"{self.field_path}__pk", flat=True,
        ).distinct()
        model = field.remote_field.model
        rows = model._default_manager.filter(pk__in=ids)
        joins, _ = ADMIN_LABELS[model]
        return [(row.pk, staff_label(row)) for row in rows.select_related(*joins).order_by("pk")]


class WorkItemAdmin(ChildOfDraftAdmin):
    form = WorkForm


class QuotationEntryForm(CommercialLineForm):
    separate_item = forms.BooleanField(required=False, label="I confirm this is a separate charge")


class QuotationLineAdmin(CommercialLineAdmin):
    form = QuotationEntryForm
    list_filter = (("quotation", CommercialDocumentFilter),)
    ordering = ("quotation_id", "display_order", "pk")


class InvoiceSourceSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        if value:
            for key, val in sources.source_values(value.instance).items():
                if key != "job_equipment_id":
                    option["attrs"]["data-source-" + key.replace("_", "-")] = str(val)
        return option


class InvoiceEntryForm(CommercialLineForm):
    class Media:
        js = ("web/invoice-source.js",)

    def clean(self):
        cleaned = super().clean()
        parent = cleaned.get("invoice") if "invoice" in self.fields else (
            self.instance.invoice if self.instance.invoice_id else None
        )
        if parent is None:
            return cleaned
        original = m.InvoiceLine.objects.filter(pk=self.instance.pk).first() if self.instance.pk else None
        ids = {parent.pk}
        if original:
            ids.add(original.invoice_id)
        # Admin POST forms are in a transaction. Acquire the same locks before
        # model validation so concurrent duplicate attempts give form errors.
        parents = list(m.Invoice.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        if len(parents) != len(ids) or any(row.status != "draft" for row in parents):
            raise ValidationError("Only draft invoices accept line changes.")
        if original and m.InvoiceLine.objects.filter(pk=original.pk).exclude(
            invoice_id=original.invoice_id,
        ).exists():
            raise ValidationError("The invoice line changed. Reload before saving.")
        selected = cleaned.get("quotation_line")
        if selected:
            sources.lock_sources([selected.pk])
            sources.allocate_quote(selected.quotation)
        elif original and original.quotation_line_id:
            sources.lock_sources([original.quotation_line_id])
        return cleaned


class InvoiceLineAdmin(CommercialLineAdmin):
    form = InvoiceEntryForm
    list_filter = (("invoice", CommercialDocumentFilter),)
    ordering = ("invoice_id", "display_order", "pk")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "quotation_line":
            rows = m.QuotationLine.objects.select_related("quotation__job_equipment__equipment")
            kwargs["queryset"] = rows if sources.can_read_sources(request.user) else rows.none()
            kwargs["widget"] = InvoiceSourceSelect
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "quotation_line":
            field.label_from_instance = sources.source_label
            field.help_text = "Optional. Select an available approved line to copy its full quantity and price. Leave blank for manual charges."
        return field

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.quotation_line_id:
            return (*fields, "invoice", "job_equipment", "quotation_line", "category",
                    "description", "quantity", "unit_price", "line_total")
        if obj and hasattr(obj, "pendingservicecharge"):
            return (
                *fields, "invoice", "job_equipment", "quotation_line",
                "quantity", "unit_price", "line_total",
            )
        return fields

    def parent_ids(self, obj, parent_id, change):
        ids = super().parent_ids(obj, parent_id, change)
        if change:
            ids.add(m.InvoiceLine.objects.values_list("invoice_id", flat=True).get(pk=obj.pk))
        return ids

    def delete_model(self, request, obj):
        self.lock_draft_parents(m.Invoice, self.parent_ids(obj, obj.invoice_id, change=True))
        super().delete_model(request, obj)


class RentalStockForm(forms.ModelForm):
    original_available = forms.IntegerField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = m.RentalItem
        fields = "__all__"
        help_texts = {
            "available": "Units available now. Confirmation deducts stock automatically. "
                         "Confirmed returns restore stock automatically.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["original_available"] = self.instance.available

    def clean_image(self):
        image = self.cleaned_data.get("image")
        if image and hasattr(image, "image"):
            if image.size > 5 * 1024 * 1024 or image.image.format not in ("JPEG", "PNG", "WEBP"):
                raise ValidationError("Upload a JPEG, PNG or WebP image, up to 5 MB.")
        return image

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk:
            # Admin change POST runs in a transaction. A stale edit to any field
            # would otherwise save the old quantity over a recent confirmation.
            current = m.RentalItem.objects.select_for_update().get(pk=self.instance.pk)
            if current.available != cleaned.get("original_available"):
                raise ValidationError("Rental stock changed. Reload the item before saving.")
        return cleaned


class RentalItemAdmin(ScopedAdmin):
    form = RentalStockForm
    fields = ("region", "name", "code", "category", "description", "image", "available",
              "original_available", "is_active")
    list_display = ("name", "region", "category", "available", "is_active")
    list_filter = ("region", "is_active")
    search_fields = ("name", "code")
    prepopulated_fields = {"code": ("name",)}

    def get_readonly_fields(self, request, obj=None):
        base = super().get_readonly_fields(request, obj)
        if obj and m.RentalOrderLine.objects.filter(item=obj).exists():
            return [*base, "region", "code"]
        return base

    def get_prepopulated_fields(self, request, obj=None):
        return {} if obj else self.prepopulated_fields


class ReadOnlyOperations(WorkflowAdmin, ReadOnlyAdmin):
    pass


class RentalOrderAdmin(ReadOnlyOperations):
    tasks = (("rental-review", "Record phone confirmation"),
             ("rental-return", "Review rental return"))
    list_display = ("id", "region", "company", "status", "created_at", "completed_at", "staff_actions")

    def get_readonly_fields(self, request, obj=None):
        return (*super().get_readonly_fields(request, obj), "rental_item_history")

    @admin.display(description="Rental items and return history")
    def rental_item_history(self, obj):
        rows = obj.items.prefetch_related("returns").order_by("pk")
        return format_html_join(
            "", "<p><strong>{}</strong> · Requested: {} · Confirmed: {} · Returned: {}</p><ul>{}</ul>",
            ((line.name_snapshot, line.quantity,
              line.confirmed_quantity if line.confirmed_quantity is not None else "Not confirmed",
              line.returned_quantity,
              format_html_join("", "<li>Return #{} · {} unit(s) · {} · {}{}</li>",
                ((r.pk, r.quantity, r.get_status_display(),
                  r.reviewed_at or r.created_at, f" · {r.reason}" if r.reason else "")
                 for r in line.returns.all())))
             for line in rows),
        )


class RescheduleAdmin(ReadOnlyOperations):
    tasks = (("visit-review", "Review requested date"),)
    list_display = ("id", "staff_actions")


class WorkStatusForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "job" in self.fields:
            field = self.fields["job"]
            field.queryset = field.queryset.filter(
                ~Q(status__in=lifecycle.TERMINAL_JOBS) | Q(pk=self.instance.job_id)
            )

    def clean(self):
        cleaned = super().clean()
        self.cancelling = False
        instance = self.instance
        target = cleaned.get("status")
        if isinstance(instance, m.ServiceJob):
            if instance.pk:
                current = lifecycle.lock_job_for_cancellation(instance.pk)
                if current.status != instance.status:
                    raise ValidationError("This job has changed. Reload before saving.")
                if target == "cancelled" and current.status != "cancelled":
                    lifecycle.check_departures(current.machines.all())
                    self.cancelling = True
        elif isinstance(instance, m.JobEquipment):
            current = lifecycle.lock_machine(instance.pk) if instance.pk else None
            if current and current.status != instance.status:
                raise ValidationError("This service has changed. Reload before saving.")
            job = cleaned.get("job")
            if job and (not current or current.job_id != job.pk):
                job = m.ServiceJob.objects.select_for_update().get(pk=job.pk)
                if job.status in lifecycle.TERMINAL_JOBS:
                    self.add_error("job", "Choose an open job for new equipment.")
                else:
                    cleaned["job"] = job
            elif job and current:
                cleaned["job"] = current.job
            if current and target == "cancelled" and current.status != "cancelled":
                lifecycle.check_departures(m.JobEquipment.objects.filter(pk=current.pk))
                self.cancelling = True
        return cleaned

    def clean_status(self):
        status = self.cleaned_data["status"]
        if status == "completed" and (
            self.instance._state.adding or self.instance.status != "completed"
        ):
            raise ValidationError("Approve the completion card to complete this work.")
        return status


class WorkCancellationAdmin:
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not getattr(form, "cancelling", False):
            return
        if isinstance(obj, m.ServiceJob):
            machines = obj.machines.all()
            reason = f"Job {obj.pk} was cancelled."
            # A completed machine is historical work, not remaining work.
            for machine in machines.exclude(status__in=lifecycle.TERMINAL_MACHINES).filter(completed_at__isnull=True):
                previous = machine.status
                machine.status = "cancelled"
                machine.save(update_fields=["status", "updated_at"])
                lifecycle.audit_cancel(request.user, machine, previous, reason)
        else:
            machines = m.JobEquipment.objects.filter(pk=obj.pk)
            reason = f"Service {obj.reference} was cancelled."
        lifecycle.cancel_unstarted(request.user, machines, reason)


class ServiceJobAdmin(WorkCancellationAdmin, ScopedAdmin):
    form = WorkStatusForm

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if "job_type" in fields:
            fields.remove("job_type")
            fields.insert(0, "job_type")
        return fields
    search_fields = ("id__exact", "company__name", "site__name", "description")
    list_filter = ("status", "job_type")

    list_display = (
        "__str__", "job_type", "status", "company", "job_site", "job_equipment",
        "amc_reference", "requested_date", first_open_visit,
    )

    def get_queryset(self, request):
        machines = (
            scoped(m.JobEquipment.objects.all(), request.user)
            .select_related("equipment", "amc_coverage__contract")
            .order_by("suffix", "pk")
        )
        rows = (
            super().get_queryset(request)
            .select_related("company", "site")
            .prefetch_related(
                Prefetch("machines", queryset=machines, to_attr="visible_job_equipment")
            )
        )
        return with_first_open_visit(rows, request.user, job_equipment__job_id=OuterRef("pk"))

    @admin.display(description="AMC reference", empty_value="—")
    def amc_reference(self, obj):
        # A parent job may contain several machines under different contracts.
        references = dict.fromkeys(
            machine.amc_coverage.contract.contract_number
            for machine in obj.visible_job_equipment if machine.amc_coverage_id
        )
        return ", ".join(references) or None

    @admin.display(description="Job site", ordering="site__name")
    def job_site(self, obj):
        return obj.site.name

    @admin.display(description="Equipment", empty_value="—")
    def job_equipment(self, obj):
        if not obj.visible_job_equipment:
            return None

        return format_html_join(
            "",
            "<div>{} · {}</div>",
            (
                (machine.reference, machine.equipment)
                for machine in obj.visible_job_equipment
            ),
        )


class MachineAdmin(WorkCancellationAdmin, WorkflowAdmin):
    form = WorkStatusForm
    job_reference_fields = ("job_id", "suffix")
    search_fields = ("equipment__serial_number", "equipment__customer_asset_number",
                     "job__company__name", "assigned_technician__user__email")
    list_filter = ("status",)

    tasks = (("assign", "Assign technician"), ("service-progress", "Record progress"))
    list_display = (
        "machine_reference",
        "job_company",
        "job_site",
        "equipment",
        "job_type",
        "work_status",
        amc_reference("amc_coverage"),
        "requested_date",
        first_open_visit,
        "quotation_status",
        "technician_assignments",
        "staff_actions",
    )
    readonly_fields = ("staff_actions", "assigned_technician", "technician_assignments")

    def task_links(self, request, obj, key, label):
        if key != "assign":
            yield from super().task_links(request, obj, key, label)
            return

        assignments = getattr(obj, "visible_assignments", ())
        labels = {}
        for purpose in m.JobAssignment.Purpose.values:
            history = [row for row in assignments if row.purpose == purpose]
            replaced = {row.previous_assignment_id for row in history}
            if any(row.status in ("pending", "accepted") for row in history):
                labels[purpose] = "Reassign technician"
            elif any(row.status == "declined" and row.pk not in replaced for row in history):
                labels[purpose] = "Assign another technician"
            else:
                labels[purpose] = "Assign technician"

        if len(set(labels.values())) == 1:
            yield from super().task_links(request, obj, key, next(iter(labels.values())))
            return
        # Different visit purposes can have different assignment states. Link
        # to the same existing form with the appropriate purpose preselected.
        for purpose, action in labels.items():
            visit = "Inspection" if purpose == m.JobAssignment.Purpose.INSPECTION else "Repair / maintenance"
            yield format_html(
                '<a href="{}">{} ({})</a>',
                reverse("portal-workflow", args=(key, obj.pk), query={"purpose": purpose}),
                action, visit,
            )

    @admin.display(description="Workspace")
    def workspace_link(self, obj):
        return format_html('<a href="{}">Open workspace</a>',
                           reverse("staff-service-workspace", args=[obj.pk]))

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        coverage_field = form.base_fields.get("amc_coverage")
        if coverage_field is None:
            return form

        coverage_field.queryset = coverage_field.queryset.select_related("contract")
        visit_date = None

        if obj and (
            request.user.has_perm("web.view_serviceappointment")
            or request.user.has_perm("web.change_serviceappointment")
        ):
            appointment = (
                scoped(obj.appointments.all(), request.user)
                .exclude(
                    status__in=(
                        m.ServiceAppointment.Status.CANCELLED,
                        m.ServiceAppointment.Status.MISSED,
                    )
                )
                .order_by(
                    F("actual_arrival").desc(nulls_last=True),
                    "-scheduled_start",
                    "-pk",
                )
                .first()
            )
            if appointment:
                visit_time = appointment.actual_arrival or appointment.scheduled_start
                visit_date = timezone.localdate(
                    visit_time, ZoneInfo(obj.job.region.timezone)
                )

        def coverage_label(coverage):
            label = staff_label(coverage)

            if visit_date is None:
                return label

            if coverage.start_date <= visit_date <= coverage.end_date:
                return f"{label} · Covers {visit_date:%d %b %Y}"

            return f"{label} · Outside coverage on {visit_date:%d %b %Y}"

        coverage_field.label_from_instance = coverage_label
        if visit_date is not None:
            coverage_field.help_text = f"Coverage dates compared with the visit on {visit_date:%d %b %Y}."

        return form

    @admin.display(description="Job equipment", ordering="job_id")
    def machine_reference(self, obj):
        return obj.reference

    @admin.display(description="Company", ordering="job__company__name")
    def job_company(self, obj):
        return obj.job.company.name

    @admin.display(description="Job site", ordering="job__site__name")
    def job_site(self, obj):
        return obj.job.site.name

    def can_view_quotation_status(self, request):
        return (
            request.user.has_perm("web.view_quotation")
            or request.user.has_perm("web.change_quotation")
        )

    def get_list_display(self, request):
        columns = super().get_list_display(request)
        if not self.can_view_quotation_status(request):
            columns = tuple(field for field in columns if field != "quotation_status")
        if settings.STAFF_UNFOLD_ENABLED:
            columns = (*columns, "workspace_link")
        return columns

    @admin.display(description="Job type", ordering="job__job_type")
    def job_type(self, obj):
        return obj.job.get_job_type_display()

    @admin.display(description="Requested date", ordering="job__requested_date")
    def requested_date(self, obj):
        return obj.job.requested_date

    @admin.display(description="Work status", ordering="status")
    def work_status(self, obj):
        return obj.get_status_display()

    @admin.display(description="Quotation status", ordering="_quotation_status")
    def quotation_status(self, obj):
        return dict(m.Quotation.Status.choices).get(obj._quotation_status, "Not created")

    def get_queryset(self, request):
        machines = super().get_queryset(request).select_related(
            "job__company", "job__site", "equipment", "amc_coverage__contract"
        )
        machines = with_first_open_visit(machines, request.user, job_equipment_id=OuterRef("pk"))
        if self.can_view_quotation_status(request):
            status = m.Quotation.Status
            now = timezone.now()
            # An approved quote remains relevant even if a newer draft exists.
            # A live sent quote also takes precedence over an unissued revision.
            quotes = scoped(m.Quotation.objects.all(), request.user).filter(
                job_equipment_id=OuterRef("pk"),
            ).annotate(
                approval_priority=Case(
                    When(status=status.APPROVED, then=Value(0)),
                    When(status=status.SENT, expires_at__gt=now, then=Value(1)),
                    default=Value(2),
                ),
                visible_status=Case(
                    When(status=status.SENT, expires_at__lte=now, then=Value(status.EXPIRED)),
                    default=F("status"), output_field=CharField(),
                ),
            ).order_by("approval_priority", "-version", "-pk")
            machines = machines.annotate(
                _quotation_status=Subquery(quotes.values("visible_status")[:1]),
            )
        if not request.user.has_perms(["web.view_jobassignment"]) and not request.user.has_perm(
            "web.change_jobassignment"
        ):
            return machines

        assignments = (
            scoped(m.JobAssignment.objects.all(), request.user)
            .select_related("technician__user")
            .order_by("purpose", "-assigned_at", "-pk")
        )
        return machines.prefetch_related(
            Prefetch("assignments", queryset=assignments, to_attr="visible_assignments")
        )

    @admin.display(description="Technician assignments")
    def technician_assignments(self, obj):
        assignments = getattr(obj, "visible_assignments", ())
        if not assignments:
            return "—"

        return format_html_join(
            "",
            "<div>{} — {} ({})</div>",
            (
                (
                    assignment.get_purpose_display(),
                    assignment.technician.user.get_full_name()
                    or assignment.technician.employee_id,
                    assignment.get_status_display(),
                )
                for assignment in assignments
            ),
        )


class AssignmentAdmin(ReadOnlyOperations):
    job_reference_fields = ("job_equipment__job_id", "job_equipment__suffix")
    search_fields = ("technician__user__email", "technician__employee_id")
    list_filter = ("purpose", "status")

    tasks = (("assignment-respond", "Accept or decline"),)
    list_display = (
        "id", "technician", "purpose", "work_status", "assignment_status",
        "assigned_at", first_open_visit, "staff_actions",
    )
    list_select_related = ("job_equipment", "technician__user")

    def get_queryset(self, request):
        rows = super().get_queryset(request).select_related("job_equipment__amc_coverage__contract")
        return with_first_open_visit(rows, request.user, assignment_id=OuterRef("pk"))

    def staff_actions(self, request, obj):
        from .repair_inspection import approved_inspection

        actions = super().staff_actions(request, obj)
        if obj is None or approved_inspection(request.user, obj) is None:
            return actions
        report_link = format_html(
            '<a href="{}">View inspection report</a>',
            reverse("portal-repair-inspection", args=[obj.pk]),
        )
        return format_html("{} · {}", actions, report_link) if actions else report_link

    @admin.display(description="Work status", ordering="job_equipment__status")
    def work_status(self, obj):
        return obj.job_equipment.get_status_display()

    @admin.display(description="Assignment status", ordering="status")
    def assignment_status(self, obj):
        return obj.get_status_display()


class PaymentAdmin(ReadOnlyOperations):
    tasks = (("payment-void", "Void entry"),)


class ReturnedReportAdmin(WorkflowAdmin):
    tasks = (("report-return", "Verify signed return"),)
    readonly_fields = (
        "status",
        "verified_by",
        "verified_at",
        "signed_pdf_sha256",
        "signer_snapshot",
        "staff_actions",
    )

    def has_change_permission(self, request, obj=None):
        return (obj is None or obj.status == "pending") and super().has_change_permission(
            request, obj
        )

    def has_delete_permission(self, request, obj=None):
        return False


class GroupAdmin(SuperuserManagement, StaffModelAdmin):
    filter_horizontal = ("permissions",)
    search_fields = ("name",)


class AMCCoverageAdmin(ScopedAdmin):
    list_display = (
        "internal_reference",
        "contract_number",
        "equipment",
        "company_name",
        "current_site",
        "start_date",
        "end_date",
        "is_active",
        "eligible_today",
    )
    list_select_related = ("contract__company", "equipment__current_site", "equipment__equipment_type")
    search_fields = ("internal_reference", "contract__contract_number", "contract__company__name",
                     "equipment__serial_number", "equipment__customer_asset_number",
                     "equipment__current_site__name")
    list_filter = ("is_active", "contract__status")

    def get_queryset(self, request):
        from .amc_eligibility import coverage_rows
        return super().get_queryset(request).annotate(
            currently_eligible=Exists(coverage_rows().filter(pk=OuterRef("pk")))
        )

    @admin.display(description="Company", ordering="contract__company__name")
    def company_name(self, obj):
        return obj.contract.company.name

    @admin.display(description="Current site", ordering="equipment__current_site__name")
    def current_site(self, obj):
        return obj.equipment.current_site.name

    @admin.display(description="Eligible today", boolean=True, ordering="currently_eligible")
    def eligible_today(self, obj):
        return obj.currently_eligible

    @admin.display(description="Contract", ordering="contract__contract_number")
    def contract_number(self, obj):
        return obj.contract.contract_number



class AppointmentForm(forms.ModelForm):
    attendance_revision = forms.CharField(required=False, widget=forms.HiddenInput)

    class Media:
        js = ("web/appointment-overlap.js",)

    class Meta:
        model = m.ServiceAppointment
        fields = "__all__"
        widgets = {"schedule_version": forms.HiddenInput}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "job_equipment" in self.fields:
            field = self.fields["job_equipment"]
            field.queryset = field.queryset.filter(
                (~Q(job__status__in=lifecycle.TERMINAL_JOBS)
                 & ~Q(status__in=lifecycle.TERMINAL_MACHINES)
                 & Q(completed_at__isnull=True))
                | Q(pk=self.instance.job_equipment_id)
            )
        if self.instance.pk:
            self.initial["attendance_revision"] = self.instance.updated_at.isoformat()
        scheduled_start = self.fields.get("scheduled_start")
        if scheduled_start is None:
            return
        scheduled_start.widget.attrs.update({
            "data-appointment-overlap-url": reverse("portal-appointment-overlap"),
            "data-appointment-id": self.instance.pk or "",
        })

    def check_duplicate(self, cleaned, current=None):
        required = ("job_equipment", "technician", "purpose", "status", *SCHEDULE_TIME_FIELDS)
        if not all(field in cleaned for field in required):
            return
        machine_id = cleaned["job_equipment"].pk
        technician = cleaned["technician"]
        technician_id = technician.pk if technician else None
        start, end = (cleaned[field] for field in SCHEDULE_TIME_FIELDS)
        if current and (
            machine_id, technician_id, cleaned["purpose"], start, end,
            cleaned["status"] in ACTIVE_APPOINTMENT_STATUSES,
        ) == (
            current.job_equipment_id, current.technician_id, current.purpose,
            current.scheduled_start, current.scheduled_end,
            current.status in ACTIVE_APPOINTMENT_STATUSES,
        ):
            # Existing overlaps must not prevent unrelated edits or cancellation.
            return
        conflict = duplicate_appointment_message(
            machine_id=machine_id, technician_id=technician_id, purpose=cleaned["purpose"],
            status=cleaned["status"], start=start, end=end, appointment_id=self.instance.pk,
        )
        if conflict:
            raise ValidationError(conflict)

    def clean(self):
        cleaned = super().clean()
        self.previous_schedule = None
        machine = cleaned.get("job_equipment")
        # Match the cancellation/attendance/reschedule lock order. If the
        # appointment can be moved, lock both machines in stable order.
        machine_ids = {pk for pk in (
            getattr(machine, "pk", None), self.instance.job_equipment_id,
        ) if pk is not None}
        locked = {pk: lifecycle.lock_machine(pk) for pk in sorted(machine_ids)}
        machine = locked.get(getattr(machine, "pk", None))
        if self.instance._state.adding:
            if machine and not lifecycle.work_open(machine):
                self.add_error("job_equipment", "Choose open work for a new appointment.")
            cleaned["schedule_version"] = 1
            self.check_duplicate(cleaned)
            return cleaned

        # Django admin wraps the change POST in a transaction. Hold the same
        # appointment lock used when customers request a new date.
        current = m.ServiceAppointment.objects.select_for_update().get(pk=self.instance.pk)
        if current.job_equipment_id != self.instance.job_equipment_id:
            raise ValidationError("This appointment has changed. Reload before saving.")
        self.previous_visit = current
        schedule_fields = {"job_equipment", "technician", "assignment", "purpose",
                           "status", "scheduled_start", "scheduled_end", "actual_arrival"}
        if (machine and not lifecycle.work_open(machine)
                and cleaned.get("status") in ACTIVE_APPOINTMENT_STATUSES
                and schedule_fields.intersection(self.changed_data)):
            self.add_error("job_equipment", "This work is closed; it cannot be scheduled again.")
        revision = cleaned.get("attendance_revision")
        if revision and revision != current.updated_at.isoformat():
            raise ValidationError("This appointment has changed. Reload to see the latest recorded times.")
        for name in ("actual_arrival", "actual_end"):
            if name in cleaned and name not in self.changed_data:
                cleaned[name] = getattr(current, name)
        if cleaned.get("schedule_version") != current.schedule_version:
            raise ValidationError("The appointment schedule has changed. Reload this page and try again.")
        if not all(field in cleaned for field in SCHEDULE_TIME_FIELDS):
            return cleaned

        previous_times = (current.scheduled_start, current.scheduled_end)
        # Admin datetime widgets omit microseconds. Keep untouched timestamps.
        for field, previous in zip(SCHEDULE_TIME_FIELDS, previous_times):
            if field not in self.changed_data:
                cleaned[field] = previous
        self.check_duplicate(cleaned, current)
        if tuple(cleaned[field] for field in SCHEDULE_TIME_FIELDS) == previous_times:
            return cleaned

        if current.reschedule_requests.filter(status__in=OPEN_RESCHEDULE_STATUSES).exists():
            raise ValidationError(
                "This appointment has an open reschedule request. "
                "Use that request to change the scheduled times."
            )
        cleaned["schedule_version"] = current.schedule_version + 1
        self.previous_schedule = previous_times
        return cleaned


class AppointmentAdmin(WorkflowAdmin):
    change_list_template = "admin/appointment_change_list.html"
    change_form_template = "admin/appointment_change_form.html"
    list_display = ("__str__", "time_on_site", "staff_actions")
    readonly_fields = ("time_on_site", "staff_actions")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "assignment", "job_equipment__job__region", "job_equipment__amc_coverage__contract"
        ).annotate(has_open_request=Exists(m.RescheduleRequest.objects.filter(
            appointment_id=OuterRef("pk"), status__in=OPEN_RESCHEDULE_STATUSES,
        )))

    @admin.display(description="Time on site", empty_value="—")
    def time_on_site(self, obj):
        return visit_attendance.duration(obj)

    def staff_actions(self, request, obj):
        if not obj or not obj.pk:
            return ""
        if obj.actual_end:
            return "Departure recorded"
        if not hasattr(request, "_attendance_profile"):
            request._attendance_profile = visit_attendance.technician(request.user)
        action = visit_attendance.available(request._attendance_profile, obj, timezone.now())
        if not action:
            return "On site" if obj.actual_arrival else "—"
        return format_html(
            '<button type="submit" class="button" form="visit-attendance" name="visit" value="{}">{}</button>',
            visit_attendance.button_token(obj, action),
            "Record arrival" if action == "arrival" else "Record departure",
        )

    form = AppointmentForm
    job_reference_fields = ("job_equipment__job_id", "job_equipment__suffix")
    search_fields = ("technician__user__email", "job_equipment__job__company__name")
    list_filter = ("purpose", "status", "scheduled_start")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change:
            from .portal_events import customer_visit_changed
            customer_visit_changed(form.previous_visit, obj)
        if form.previous_schedule is not None:
            record_schedule_change(request.user, obj, form.previous_schedule, source="admin")


class CustomerSiteAdmin(ScopedAdmin):
    search_fields = ("name", "company__name", "address", "region__name", "region__code")


class EquipmentAdmin(ScopedAdmin):
    search_fields = ("serial_number", "customer_asset_number", "model_name", "brand", "company__name")
    list_display = ("equipment_reference", "company_name", "site_name")
    list_filter = (("company", admin.RelatedOnlyFieldListFilter), "is_retired")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("current_site")

    @admin.display(description="Equipment", ordering="serial_number")
    def equipment_reference(self, obj):
        return str(obj)

    @admin.display(description="Company", ordering="company__name")
    def company_name(self, obj):
        return obj.company.name

    @admin.display(description="Current site", ordering="current_site__name")
    def site_name(self, obj):
        return obj.current_site.name


class RegionAdmin(ScopedAdmin):
    # Keep scoped read access. Even a custom staff grant must not allow writes.
    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


ADMIN_CLASSES = {
    m.Region: RegionAdmin,
    m.EquipmentType: StaffModelAdmin,
    m.Equipment: EquipmentAdmin,
    m.CustomerSite: CustomerSiteAdmin,
    m.ServiceAppointment: AppointmentAdmin,
    m.AMCEquipmentCoverage: AMCCoverageAdmin,
    m.ServiceJob: ServiceJobAdmin,
    m.JobEquipment: MachineAdmin,
    m.JobAssignment: AssignmentAdmin,
    m.InspectionReport: InspectionAdmin,
    m.JobCompletionCard: CompletionAdmin,
    m.Invoice: InvoiceAdmin,
    m.Quotation: QuoteAdmin,
    m.Payment: PaymentAdmin,
    m.EmployeeProfile: EmployeeAdmin,
    m.RentalItem: RentalItemAdmin,
    m.RentalOrder: RentalOrderAdmin,
    m.RescheduleRequest: RescheduleAdmin,
    m.EmailApprovalSubmission: ReturnedReportAdmin,
    m.DocumentApproval: ReadOnlyAdmin,
    m.GeneratedDocument: GeneratedDocumentAdmin,
    m.Notification: NotificationAdmin,
    m.NotificationDelivery: ReadOnlyAdmin,
    m.QuoteEmailRequest: ReadOnlyAdmin,
    m.RentalOrderLine: ReadOnlyAdmin,
    m.AMCMonthlySummary: ReadOnlyAdmin,
    m.ReminderOccurrence: ReadOnlyAdmin,
    **{model: ChildOfDraftAdmin for model in ChildOfDraftAdmin.parents},
    m.CompletionWorkItem: WorkItemAdmin,
    m.InspectionFinding: InspectionFindingAdmin,
    m.InvoiceLine: InvoiceLineAdmin,
    m.QuotationLine: QuotationLineAdmin,
}
