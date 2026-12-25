"""Personal inbox events. No customer delivery queue or historical backfill."""
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import models as m


OPERATIONS = ("Manager", "Admin")
SALES = ("Sales Executive",)
LINKS = ("assignment", "appointment", "job_equipment", "invoice", "quotation", "document")
DIRECT = {m.Notification._meta.get_field(f).related_model: f for f in LINKS}
# These records have no Notification FK. Only exact, scoped change URLs are valid.
EXTRA = (m.CustomerCompany, m.ServiceJob, m.RentalOrder, m.RescheduleRequest,
         m.InspectionReport, m.JobCompletionCard, m.EmailApprovalSubmission,
         m.Region, m.AMCContract, m.AMCEquipmentCoverage)


def change_url(model, pk):
    return reverse(f"admin:web_{model._meta.model_name}_change", args=[pk])


def send(actor, target, recipients, event, key, title, message, *, preview=False):
    model = type(target)
    link = {DIRECT[model]: target} if model in DIRECT else {}
    if not link and model not in EXTRA:
        raise ValueError("Unknown inbox target")
    from .portal_admin import scoped

    delivered = 0
    for user in recipients:
        if not user or not user.is_active or not user.is_staff or user == actor:
            continue
        opts = model._meta
        if not any(user.has_perm(f"web.{verb}_{opts.model_name}") for verb in ("view", "change")):
            continue
        if not scoped(model.objects.filter(pk=target.pk), user).exists():
            continue
        identity = dict(recipient=user, event_key=f"staff:v2:{key}")
        if preview:
            delivered += int(not m.Notification.objects.filter(**identity).exists())
            continue
        _, created = m.Notification.objects.get_or_create(
            **identity,
            defaults=dict(event_type=event, title=title[:200], message=message,
                          destination_path=change_url(model, target.pk), **link),
        )
        delivered += int(created)
    return delivered


def regional(region, roles=OPERATIONS):
    if not region:
        return m.User.objects.none()
    return (
        m.User.objects.filter(
            Q(employee__region_id=region) | Q(employee__global_scope=True),
            is_active=True, is_staff=True, is_superuser=False, groups__name__in=roles,
        )
        .exclude(groups__name="Technician").distinct()
    )


def technician(profile):
    if profile and profile.user.groups.filter(name="Technician").exists():
        return [profile.user]
    return []


def visit_changed(actor, visit, created=False):
    from .portal_events import visit_window

    if not visit.technician_id or visit.status not in ("planned", "confirmed", "cancelled"):
        return
    if visit.job_equipment.job.is_historical_import or visit.scheduled_end <= timezone.now():
        return
    if created and visit.status == "cancelled":
        return
    purpose = "inspection" if visit.purpose == "inspection" else "repair"
    if visit.assignment_id and not visit.job_equipment.assignments.filter(
        pk=visit.assignment_id, purpose=purpose, technician_id=visit.technician_id,
        status__in=["pending", "accepted"],
    ).exists():
        return
    state = "cancelled" if visit.status == "cancelled" else "scheduled" if created else "updated"
    send(actor, visit, technician(visit.technician),
         "appointment_scheduled" if created else "visit_changed",
         f"visit:{visit.pk}:{visit.schedule_version}:{visit.updated_at.isoformat()}",
         f"{visit.get_purpose_display()} visit {state} · {visit.job_equipment.reference}",
         visit_window(visit))


def admin_saved(actor, obj, change, fields):
    if isinstance(obj, m.ServiceAppointment):
        if not change or {"scheduled_start", "scheduled_end", "technician", "assignment",
                          "purpose", "status", "job_equipment"}.intersection(fields):
            visit_changed(actor, obj, not change)
    elif isinstance(obj, m.InternalPurchaseReport):
        if obj.status == "submitted" and (not change or "status" in fields):
            workflow_event(actor, "purchase.submitted", obj)
    elif isinstance(obj, m.EmailApprovalSubmission) and not change and obj.status == "pending":
        workflow_event(actor, "return.pending", obj)
    elif isinstance(obj, m.ServiceUpdate) and not change:
        workflow_event(actor, "service.progress", obj)


def workflow_event(actor, action, obj):
    key = f"{action}:{obj.pk}"

    def team(region, event, title, message, roles=OPERATIONS, target=None):
        # Keep the original audience so a later role change can revoke access.
        audience = "both" if roles == OPERATIONS + SALES else "sales" if roles == SALES else "ops"
        return send(actor, target or obj, regional(region, roles), event,
                    f"team:{region}:{audience}:{key}", title, message)

    if action == "assignment.dispatched":
        previous = obj.previous_assignment
        if previous and previous.status == "reassigned":
            send(actor, previous, technician(previous.technician), "reassigned",
                 f"removed:{previous.pk}", "Assignment removed",
                 f"You are no longer assigned to the {previous.purpose} visit for {previous.job_equipment.reference}.")
        send(actor, obj, technician(obj.technician), "assignment", key,
             f"{obj.get_purpose_display()} assigned · {obj.job_equipment.reference}",
             "Please accept or decline this assignment.")
    elif action in ("assignment.accepted", "assignment.declined"):
        text = f"{obj.technician.user.email} {obj.status} the {obj.purpose} visit."
        if obj.status == "declined":
            text += f" Reason: {obj.decline_reason}"
        send(actor, obj, [obj.assigned_by], "assignment_response", key,
             f"Assignment {obj.status} · {obj.job_equipment.reference}", text)
        if action == "assignment.accepted" and obj.previous_assignment_id and obj.assigned_by_id:
            from .assignment_visits import can_update, outstanding
            from .portal_events import visit_window

            if can_update(obj.assigned_by):
                for visit in outstanding(obj.previous_assignment):
                    send(actor, visit, [obj.assigned_by], "visit_changed",
                         f"handoff:{obj.pk}:{visit.pk}",
                         f"Appointment review · {obj.job_equipment.reference}",
                         f"{obj.technician.employee_id} accepted assignment #{obj.pk}. "
                         f"Review appointment #{visit.pk} · {visit_window(visit)}. "
                         "Check availability and update the linked assignment and technician.")
    elif action == "customer.registered":
        title = "New customer registration"
        message = f"{obj.name} is awaiting account approval."
        if not team(obj.region_id, "customer_registered", title, message):
            send(actor, obj, m.User.objects.filter(is_superuser=True), "customer_registered",
                 f"fallback:{key}", title, message)
        sales_only = regional(obj.region_id, SALES).exclude(groups__name__in=OPERATIONS)
        send(actor, obj, sales_only, "customer_registered",
             f"team:{obj.region_id}:sales:{key}", title, message)
    elif action == "service.requested":
        team(obj.region_id, "service_requested", f"New service request #{obj.pk}",
             f"{obj.company.name} requested service at {obj.site.name}.")
    elif action == "rental.requested":
        team(obj.region_id, "rental_requested", f"New rental order #{obj.pk}",
             f"Review the rental request from {obj.company.name}.")
    elif action == "rental.return_requested":
        order = obj.line.order
        team(order.region_id, "rental_requested", f"Rental return requested #{order.pk}",
             f"{order.company.name} requested return of {obj.quantity} unit(s) of {obj.line.name_snapshot}.",
             target=order)
    elif action in ("visit.reschedule_requested", "visit.accept_alternative", "visit.withdraw"):
        title = {"visit.reschedule_requested": "Visit change requested",
                 "visit.accept_alternative": "Alternative date accepted",
                 "visit.withdraw": "Visit change withdrawn"}[action]
        if action == "visit.accept_alternative":
            key += f":{obj.alternative_accepted_at.isoformat()}"
        team(obj.appointment.job_equipment.job.region_id, "visit_request", title,
             f"Service {obj.appointment.job_equipment.reference} · Request #{obj.pk}")
    elif action == "visit.reviewed" and obj.status == "accepted":
        visit_changed(actor, m.ServiceAppointment.objects.get(pk=obj.appointment_id))
    elif action in ("service.progress", "purchase.submitted"):
        machine = obj.job_equipment
        if action == "purchase.submitted":
            team(machine.job.region_id, "purchase_submitted", "Purchase report submitted",
                 f"Service {machine.reference} · Report #{obj.pk}", target=machine)
        elif obj.status in ("on_hold", "awaiting_parts"):
            team(machine.job.region_id, "service_progress", f"Service {machine.reference}",
                 obj.get_status_display(), target=machine)
    elif action == "return.pending":
        doc = obj.source_document
        report = doc.inspection_report or doc.completion_card
        if report:
            team(report.job_equipment.job.region_id, "signed_return", "Signed return received",
                 f"Verify the signed document for {report.job_equipment.reference}.", SALES)
    elif action in ("inspection.finalized", "inspection.submitted", "completion.submitted",
                    "inspection.approved", "completion.approved"):
        machine = obj.job_equipment
        inspection = action.startswith("inspection.")
        kind = "Inspection report" if inspection else "Completion card"
        state = action.split(".")[1]
        event = {"submitted": "report_approval", "approved": "report_approved",
                 "finalized": "internal_finalized"}[state]
        title = f"{kind} {state} · {machine.reference}"
        message = f"Service {machine.reference} · Version {obj.version}"
        roles = OPERATIONS + SALES if action == "inspection.approved" else OPERATIONS
        team(machine.job.region_id, event, title, message, roles)
        if state == "approved" and machine.assignments.filter(
            pk=obj.assignment_id, technician_id=obj.technician_id,
            purpose="inspection" if inspection else "repair", status="accepted",
        ).exists():
            send(actor, obj, technician(obj.technician), event, key, title, message)
    elif action in ("quotation.issued", "quotation.approved", "quotation.rejected"):
        team(obj.region_id, "quotation_sent" if action == "quotation.issued" else "quotation_decision",
             f"Quotation {obj.get_status_display().lower()} · {obj.job_equipment.reference}",
             f"{obj.number} · Version {obj.version}", OPERATIONS + SALES)
    elif action in ("invoice.issued", "payment.posted", "credit.issued"):
        invoice = obj if action == "invoice.issued" else obj.invoice
        event, title = {"invoice.issued": ("invoice_issued", "Invoice issued"),
                        "payment.posted": ("payment_recorded", "Payment recorded"),
                        "credit.issued": ("credit_issued", "Credit note issued")}[action]
        team(invoice.region_id, event, title, f"Invoice {invoice.number} · {invoice.company.name}",
             target=invoice)


def overdue_details(visit, window, at):
    """Describe lateness at the time of the alert, even after a visit is closed."""
    minutes = max(0, int((at - visit.scheduled_end).total_seconds() // 60))
    if minutes < 1:
        duration = "Less than a minute"
    else:
        for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
            if minutes >= size:
                count = minutes // size
                duration = f"{count} {unit}" + ("" if count == 1 else "s")
                break
    technician_id = visit.technician.employee_id if visit.technician_id else "Unassigned"
    return (f"{visit.get_purpose_display()} · Technician: {technician_id}\n"
            f"{window}\n{duration} overdue when notified")
