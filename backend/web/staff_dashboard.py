"""Read-only overview and service workspace for the existing staff admin."""
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import models as m
from .record_labels import RECORD_LABELS


NAVIGATION = (
    ("Operations", (
        ("jobequipment", "Service workspace", "engineering"),
        ("servicejob", "Service requests", "assignment"),
        ("jobassignment", "Assignments", "assignment_ind"),
        ("serviceappointment", "Appointments", "calendar_month"),
        ("reschedulerequest", "Reschedule requests", "event_repeat"),
    )),
    ("Reports & billing", (
        ("inspectionreport", "Inspection reports", "fact_check"),
        ("quotation", "Quotations", "request_quote"),
        ("jobcompletioncard", "Completion cards", "task_alt"),
        ("invoice", "Invoices", "receipt_long"),
        ("payment", "Payments", "payments"),
        ("generateddocument", "PDF documents", "picture_as_pdf"),
        ("emailapprovalsubmission", "Signed returns", "mark_email_read"),
    )),
    ("Customers & assets", (
        ("customercompany", "Customers", "business"),
        ("customersite", "Sites", "location_on"),
        ("equipment", "Equipment", "forklift"),
        ("amccontract", "AMC contracts", "handshake"),
        ("amcequipmentcoverage", "AMC coverage", "event_available"),
        ("amcmonthlysummary", "AMC reports", "description"),
        ("rentalorder", "Rental orders", "local_shipping"),
        ("rentalitem", "Rental equipment", "inventory_2"),
    )),
    ("Administration", (
        ("employeeprofile", "Employees", "badge"),
        ("user", "Users", "group"),
        ("region", "Regions", "public"),
        ("reminderpolicy", "Reminder settings", "schedule"),
        ("documenttemplate", "PDF templates", "article"),
    )),
)


def global_context(request):
    return {"staff_unfold": True}


def navigation(request):
    # Admin registrations and permissions are authoritative, including
    # SuperuserManagement and any role-specific permission overrides.
    allowed = {
        item["object_name"].lower(): item
        for app in admin.site.get_app_list(request)
        if app["app_label"] == "web"
        for item in app["models"]
        if item.get("admin_url")
    }
    groups = [{"items": [
        {"title": "Overview", "icon": "space_dashboard", "link": reverse("admin:index")},
        {"title": "My notifications", "icon": "notifications", "link": reverse("staff-inbox")},
    ]}]
    for title, entries in NAVIGATION:
        items = [
            {"title": label, "icon": icon, "link": allowed[name]["admin_url"]}
            for name, label, icon in entries if name in allowed
        ]
        if items:
            groups.append({"title": title, "separator": True, "items": items})
    return groups


def can_view(request, model):
    return admin.site.get_model_admin(model).has_view_or_change_permission(request)


def visible(request, model):
    if not can_view(request, model):
        return model.objects.none()
    # Use the existing admin queryset so model-specific visibility and
    # annotations stay consistent with the original screens.
    return admin.site.get_model_admin(model).get_queryset(request)


def change_url(obj):
    return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk])


def list_url(model):
    return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")


def role_label(user):
    if user.is_superuser:
        return "Superuser"
    return ", ".join(user.groups.order_by("name").values_list("name", flat=True)) or "Staff"


def dashboard(request, context):
    user = request.user
    employee = getattr(user, "employee", None)
    cards = []
    machines = visible(request, m.JobEquipment)
    active = machines.exclude(status__in=("completed", "cancelled")).exclude(
        job__status__in=("closed", "completed", "cancelled")
    )

    def card(model, name, icon, criteria):
        if can_view(request, model):
            cards.append({"label": name, "icon": icon,
                          "count": visible(request, model).filter(criteria).count(),
                          "url": list_url(model)})

    if can_view(request, m.JobEquipment):
        cards.append({"label": "Active services", "icon": "engineering",
                      "count": active.count(), "url": list_url(m.JobEquipment)})
    card(m.JobAssignment, "Pending assignments", "assignment_ind", Q(status="pending", ended_at=None))
    card(m.InspectionReport, "Inspections awaiting approval", "fact_check", Q(status=m.DocumentStatus.PENDING))
    card(m.Quotation, "Quotations awaiting decision", "request_quote",
         Q(status="sent", expires_at__gt=timezone.now()))
    card(m.JobCompletionCard, "Completion cards awaiting approval", "task_alt", Q(status=m.DocumentStatus.PENDING))
    card(m.Invoice, "Draft invoices", "receipt_long", Q(status="draft"))

    rows = []
    model_admin = admin.site.get_model_admin(m.JobEquipment)
    for machine in active.order_by("-updated_at", "-pk")[:12]:
        if not model_admin.has_view_or_change_permission(request, machine):
            continue
        rows.append({
            "machine": machine,
            "url": reverse("staff-service-workspace", args=[machine.pk]),
            "actions": model_admin.staff_actions(request, machine),
        })
    from .templatetags.staff_bell import staff_summary
    context.update(
        staff_feed=staff_summary(request),
        title="Operations overview", staff_cards=cards, service_rows=rows,
        service_list=list_url(m.JobEquipment) if can_view(request, m.JobEquipment) else "",
        staff_role=role_label(user),
        staff_region=("All regions" if user.is_superuser or (employee and employee.global_scope)
                      else employee.region.name if employee and employee.region_id
                      else "No region assigned"),
        staff_name=user.get_full_name() or user.email,
        staff_today=timezone.localdate(),
        staff_navigation=navigation(request),
    )
    return context


def _section(request, title, model, filter_q):
    if not can_view(request, model):
        return None
    model_admin = admin.site.get_model_admin(model)
    records = []
    # Keep history available at the ordinary admin list. The overview shows
    # the newest records, not a synthetic state or inferred approval.
    for obj in visible(request, model).filter(filter_q).order_by("-pk")[:10]:
        if not model_admin.has_view_or_change_permission(request, obj):
            continue
        status = getattr(obj, "get_status_display", lambda: "")()
        label = RECORD_LABELS.get(type(obj))
        # Avoid displaying relation details that the existing ModelAdmin does
        # not expose. Record labels are already used on the ordinary admin.
        label = label[1](obj) if label else str(obj)
        actions = model_admin.staff_actions(request, obj) if hasattr(model_admin, "staff_actions") else ""
        pdf = ""
        if (isinstance(obj, m.GeneratedDocument) and obj.status == "ready" and obj.file
                and request.user.has_perm("web.view_generateddocument")):
            pdf = reverse("portal-staff-file", args=["pdf", obj.pk, "file"])
        records.append({"label": label, "status": status, "url": change_url(obj),
                        "actions": actions, "pdf": pdf})
    return {"title": title, "records": records, "url": list_url(model)}


@require_GET
def workspace(request, pk):
    if not can_view(request, m.JobEquipment):
        raise PermissionDenied()
    model_admin = admin.site.get_model_admin(m.JobEquipment)
    machine = get_object_or_404(visible(request, m.JobEquipment), pk=pk)
    if not model_admin.has_view_or_change_permission(request, machine):
        raise PermissionDenied()

    related = Q(job_equipment_id=machine.pk)
    sections = [
        _section(request, "Assignments", m.JobAssignment, related),
        _section(request, "Appointments", m.ServiceAppointment, related),
        _section(request, "Inspection reports", m.InspectionReport, related),
        _section(request, "Quotations", m.Quotation, related),
        _section(request, "Completion cards", m.JobCompletionCard, related),
        _section(request, "Invoices for this job", m.Invoice, Q(job_id=machine.job_id)),
        _section(request, "Generated documents", m.GeneratedDocument,
                 Q(inspection_report__job_equipment_id=pk)
                 | Q(completion_card__job_equipment_id=pk)
                 | Q(quotation__job_equipment_id=pk)
                 | Q(internal_purchase_report__job_equipment_id=pk)
                 | Q(invoice__job_id=machine.job_id)),
    ]
    context = {
        **admin.site.each_context(request),
        "title": f"Service {machine.reference}",
        "machine": machine,
        "machine_url": change_url(machine),
        "machine_actions": model_admin.staff_actions(request, machine),
        "sections": [section for section in sections if section is not None],
        "service_list": list_url(m.JobEquipment),
    }
    return render(request, "admin/staff_workspace.html", context)
