"""Personal admin inbox. Staff events use staff: keys and a linked admin record."""
from datetime import timedelta

from django import forms
from django.contrib import admin
from django.core.paginator import Paginator
from django.db.models import Case, CharField, Exists, OuterRef, Q, Value, When
from django.db.models.functions import Cast, Concat
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import resolve, reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from . import models as m
from .models import Notification
from .portal_admin import scoped
from .staff_events import EXTRA, LINKS, OPERATIONS, SALES, change_url, overdue_details


def extra_links(request):
    # Compare with canonical URLs constructed from currently accessible records.
    # No arbitrary destination (even a same-site path) is ever followed.
    allowed = Q(pk__in=[])
    for model in EXTRA:
        if admin.site.get_model_admin(model).has_view_permission(request):
            prefix, suffix = change_url(model, "__pk__").rsplit("__pk__", 1)
            paths = scoped(model.objects.all(), request.user).order_by().annotate(
                inbox_url=Concat(Value(prefix), Cast("pk", CharField()), Value(suffix),
                                 output_field=CharField())
            ).values("inbox_url")
            allowed |= Q(destination_path__in=paths)
    return allowed


def target(request, note):
    for field in LINKS:
        if getattr(note, field + "_id"):
            return getattr(note, field)
    match = resolve(note.destination_path)
    for model in EXTRA:
        if match.view_name == f"admin:web_{model._meta.model_name}_change":
            return get_object_or_404(scoped(model.objects.all(), request.user),
                                     pk=match.kwargs["object_id"])
    raise Http404


def personal(request):
    user = request.user
    if not user.is_active or not user.is_staff:
        return Notification.objects.none()
    rows = Notification.objects.filter(recipient=user, event_key__startswith="staff:")
    if not rows.exists():
        return rows.none()
    if not user.is_superuser:
        rows = rows.exclude(event_key__startswith="staff:v2:fallback:")
    groups = set(user.groups.values_list("name", flat=True))
    employee = getattr(user, "employee", None)
    from .assignment_visits import can_update
    if not can_update(user, groups):
        rows = rows.exclude(event_key__startswith="staff:v2:handoff:")
    visible = ~Q(event_key__startswith="staff:v2:team:")
    if employee and "Technician" not in groups:
        audiences = []
        if groups.intersection(OPERATIONS):
            audiences.append("ops")
        if groups.intersection(SALES):
            audiences.append("sales")
        if audiences:
            audiences.append("both")
            if "Admin" in groups:
                audiences.append("admin")
            if groups.intersection(("Manager", "Sales Executive")):
                audiences.append("followup")
            # Keep the original role restriction even for global employees.
            if employee.global_scope:
                pattern = r"^staff:v2:team:[0-9]+:(" + "|".join(audiences) + "):"
                visible |= Q(event_key__regex=pattern)
            elif employee.region_id:
                for audience in audiences:
                    prefix = f"staff:v2:team:{employee.region_id}:{audience}:"
                    visible |= Q(event_key__startswith=prefix)
    rows = rows.filter(visible)
    # Compare against the recipient's visible history before inbox filters or
    # pagination. Visit requests are linked by their canonical admin URL.
    newer = rows.filter(
        event_type=OuterRef("event_type"), destination_path=OuterRef("destination_path"),
    ).filter(
        Q(created_at__gt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), pk__gt=OuterRef("pk"))
    )
    rows = rows.annotate(has_newer_visit=Case(
        When(event_type__in=("visit_request", "amc_due"), then=Exists(newer)), default=False,
    ))
    # Check every linked record, including after a role or region change.
    linked = Q()
    for field in LINKS:
        model = Notification._meta.get_field(field).related_model
        model_admin = admin.site.get_model_admin(model)
        empty = Q(**{field + "__isnull": True})
        linked |= ~empty
        if model_admin.has_view_permission(request):
            allowed = scoped(model.objects.all(), user).order_by().values("pk")
            rows = rows.filter(empty | Q(**{field + "_id__in": allowed}))
        else:
            rows = rows.filter(empty)
    # Assignment replies are private to the dispatcher, even within one region.
    if not user.is_superuser:
        rows = rows.filter(
            Q(assignment=None) | Q(assignment__technician__user=user) | Q(assignment__assigned_by=user)
        )
    extra = Q(event_key__startswith="staff:v2:") & ~linked
    if rows.filter(extra).exists():
        linked |= extra & extra_links(request)
    return rows.filter(linked)


RECORD_LABELS = {
    m.GeneratedDocument: "View document",
    m.Region: "View region", m.AMCContract: "View contract",
    m.AMCEquipmentCoverage: "View coverage",
    m.JobAssignment: "View assignment", m.ServiceAppointment: "View appointment",
    m.JobEquipment: "View service", m.ServiceJob: "View service request",
    m.Quotation: "View quotation", m.Invoice: "View invoice",
    m.CustomerCompany: "View customer", m.InspectionReport: "View inspection",
    m.JobCompletionCard: "View completion card", m.RescheduleRequest: "View request",
    m.RentalOrder: "View rental order", m.EmailApprovalSubmission: "View signed return",
}


def shortcut(request, note, obj):
    """Resolve from current state on both render and POST. Never execute a decision."""
    from .staff_forms import task_available

    user = request.user
    event = note.event_type
    task = purpose = None
    if event == "invoice_needed" and isinstance(obj, m.ServiceJob):
        from .commercial_alerts import invoice_candidates
        if (user.has_perm("web.add_invoice") and
                invoice_candidates(obj.region, timezone.now()).filter(pk=obj.pk).exists()):
            return "Create invoice", reverse("admin:web_invoice_add", query={
                "company": obj.company_id, "job": obj.pk, "region": obj.region_id,
                "currency": obj.region.currency,
            })
    if event == "completion_late" and isinstance(obj, m.JobEquipment):
        if (obj.estimated_completion and obj.estimated_completion < timezone.now()
                and not obj.completed_at and obj.job.status != "completed"
                and note.event_key.endswith(":" + obj.estimated_completion.isoformat())):
            task, label = "service-progress", "Record progress"
    if event == "payment_overdue" and isinstance(obj, m.Invoice) and obj.is_overdue:
        task, label = "invoice-pay", "Record payment"
    if event == "quotation_expired" and isinstance(obj, m.Quotation):
        if (obj.expires_at and (obj.is_expired or obj.status == "expired") and not hasattr(obj, "next_version")
                and obj.job_equipment.job.status not in ("completed", "closed", "cancelled")
                and obj.job_equipment.status not in ("completed", "cancelled")
                and note.event_key.endswith(":" + obj.expires_at.isoformat())
                and user.has_perm("web.change_quotation")):
            task, label = "quotation-revision", "Create revision"
    if isinstance(obj, m.Region) and event == "amc_overdue":
        if user.has_perm("web.view_amcequipmentcoverage"):
            return "View overdue maintenance", reverse("staff-amc-overdue", args=[obj.pk])
    if isinstance(obj, m.AMCEquipmentCoverage) and event == "amc_due":
        if not note.has_newer_visit and note.event_key.endswith(f":{obj.pk}:{obj.next_service_due_date}"):
            from .staff_maintenance import maintenance_action
            return maintenance_action(user, obj)
    if isinstance(obj, m.JobAssignment):
        if event in ("assignment", "dispatch_due") and obj.status == "pending":
            if (obj.job_equipment.status in ("completed", "cancelled")
                    or obj.job_equipment.job.status in ("closed", "completed", "cancelled")):
                return None
            if event == "assignment" and note.recipient.notifications.filter(
                event_key=f"staff:v2:remind:dispatch:{obj.pk}"
            ).exists():
                return None
            task, label = "assignment-respond", "Respond to assignment"
        elif event == "dispatch_late" and obj.assigned_by_id == user.pk:
            machine = obj.job_equipment
            if (obj.status == "pending" and not obj.ended_at and not obj.responded_at
                    and not hasattr(obj, "replacement_assignment")
                    and machine.job.status != "completed" and not machine.completed_at
                    and not machine.job.is_historical_import
                    and task_available(user, "assign", machine)
                    and scoped(m.JobEquipment.objects.all(), user).filter(pk=machine.pk).exists()):
                return "Reassign technician", reverse(
                    "portal-workflow", args=["assign", machine.pk], query={"escalation": note.pk}
                )
        elif (event == "assignment_response" and obj.status == "declined"
              and obj.assigned_by_id == user.pk and not hasattr(obj, "replacement_assignment")):
            task, label, purpose = "assign", "Reassign technician", obj.purpose
            obj = obj.job_equipment
    elif isinstance(obj, m.Quotation) and event == "quotation_decision" and obj.status == "approved":
        task, label, purpose = "assign", "Assign repair technician", "repair"
        obj = obj.job_equipment
    elif isinstance(obj, m.RentalOrder) and event == "rental_requested":
        task, label = (("rental-return", "Review rental return") if obj.status == "confirmed"
                       else ("rental-review", "Review rental order"))
    elif isinstance(obj, m.RescheduleRequest) and event == "visit_request":
        if note.has_newer_visit:
            return None
        if obj.appointment.status in ("planned", "confirmed"):
            task = "visit-review"
            label = "Confirm appointment" if obj.alternative_accepted_at else "Review request"
    elif isinstance(obj, m.EmailApprovalSubmission) and event == "signed_return":
        task, label = "report-return", "Verify signed return"
    if not task or not task_available(user, task, obj):
        return None
    if task == "assign":
        if (not scoped(m.JobEquipment.objects.all(), user).filter(pk=obj.pk).exists()
                or obj.assignments.filter(purpose=purpose, status__in=("pending", "accepted")).exists()):
            return None
    query = {"purpose": purpose} if purpose else None
    return label, reverse("portal-workflow", args=[task, obj.pk], query=query)


def prepare(request, rows):
    # Batch-load only the visible page. personal() has already scoped every link.
    notes = list(rows.select_related("appointment__technician", "assignment__technician", "assignment__replacement_assignment",
                                     "assignment__job_equipment__job", "quotation__job_equipment__job"))
    pending = {}
    for note in notes:
        field = next((f for f in LINKS if getattr(note, f + "_id")), None)
        if field:
            note.record = getattr(note, field)
            continue
        match = resolve(note.destination_path)
        for model in EXTRA:
            if match.view_name == f"admin:web_{model._meta.model_name}_change":
                pk = int(match.kwargs["object_id"])
                pending.setdefault(model, {}).setdefault(pk, []).append(note)
                break
    for model, group in pending.items():
        records = model.objects.all()
        if model is m.RescheduleRequest:
            records = records.select_related("appointment")
        elif model is m.CustomerCompany:
            records = records.select_related("account_holder")
        for pk, obj in records.in_bulk(group).items():
            for note in group[pk]:
                note.record = obj
    for note in notes:
        obj = getattr(note, "record", None)
        # Older reminders stored only the scheduled window. Enrich them for
        # display if the appointment still represents the same schedule.
        if (note.event_type == "visit_late" and isinstance(obj, m.ServiceAppointment)
                and "\n" not in note.message and note.event_key.endswith(
                    f":{obj.pk}:{obj.schedule_version}:{obj.scheduled_start.isoformat()}"
                )):
            note.message = overdue_details(obj, note.message, note.created_at)
        note.record_label = RECORD_LABELS.get(type(obj), "View record")
        if isinstance(obj, m.ServiceAppointment) and note.event_key.startswith("staff:v2:handoff:"):
            from .assignment_visits import needs_update
            if needs_update(request, note, obj):
                note.record_label = "Update appointment"
        if note.event_type == "invoice_needed":
            note.record_label = "View job"
        if (note.event_type == "customer_registered" and isinstance(obj, m.CustomerCompany)
                and obj.account_holder.account_status == "pending_approval"
                and admin.site.get_model_admin(type(obj)).has_change_permission(request, obj)):
            note.record_label = "Review registration"
        if obj is not None:
            note.shortcut = shortcut(request, note, obj)
    return notes


def summary(request):
    rows = personal(request)
    return {"latest": prepare(request, rows[:5]), "unread": rows.filter(read_at=None).count()}


@require_GET
def preview(request):
    return render(request, "admin/staff_preview.html", summary(request))


class Filters(forms.Form):
    state = forms.ChoiceField(required=False, label="Read status", choices=[
        ("", "All"), ("unread", "Unread"), ("read", "Read"),
    ])
    event = forms.ChoiceField(required=False, label="Type")
    period = forms.ChoiceField(required=False, label="Date", choices=[
        ("", "Any date"), ("1", "Last 24 hours"), ("7", "Last 7 days"), ("30", "Last 30 days"),
    ])


@require_http_methods(["GET", "POST"])
def inbox(request):
    rows = personal(request)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "all":
            rows.filter(read_at=None).update(read_at=timezone.now(), updated_at=timezone.now())
        elif action in ("read", "open", "workflow"):
            pk = request.POST.get("note", "")
            if not pk.isascii() or not pk.isdigit() or len(pk) > 18:
                raise Http404
            note = get_object_or_404(rows, pk=pk)
            if action in ("open", "workflow"):
                # Never redirect to arbitrary text stored in destination_path.
                obj = target(request, note)
                model_admin = admin.site.get_model_admin(type(obj))
                if not model_admin.has_view_permission(request, obj):
                    raise Http404
                url = reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change",
                              args=[obj.pk])
                if action == "workflow":
                    current = shortcut(request, note, obj)
                    if current:
                        url = current[1]
            rows.filter(pk=pk, read_at=None).update(read_at=timezone.now(), updated_at=timezone.now())
            if action in ("open", "workflow"):
                return redirect(url)
        else:
            raise Http404
        return redirect(request.get_full_path())

    form = Filters(request.GET)
    types = set(rows.order_by().values_list("event_type", flat=True).distinct())
    form.fields["event"].choices = [("", "All types")] + [
        (key, label) for key, label in Notification.Event.choices if key in types
    ]
    if form.is_valid():
        data = form.cleaned_data
        if data["state"]:
            rows = rows.filter(read_at__isnull=data["state"] == "unread")
        if data["event"]:
            rows = rows.filter(event_type=data["event"])
        if data["period"]:
            rows = rows.filter(created_at__gte=timezone.now() - timedelta(days=int(data["period"])))
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    page.object_list = prepare(request, page.object_list)
    return render(request, "admin/staff_inbox.html", {
        **admin.site.each_context(request), "title": "My notifications", "filters": form,
        "page": page,
    })
