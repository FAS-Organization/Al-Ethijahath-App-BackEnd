from zoneinfo import ZoneInfo

from django.db.models.signals import post_save
from django.utils import timezone
from django.dispatch import receiver

from customer.notices import notify
from .models import (
    CreditNote,
    GeneratedDocument,
    Invoice,
    JobCompletionCard,
    Payment,
    Quotation,
    RescheduleRequest,
    ServiceAppointment,
    ServiceUpdate,
)


@receiver(post_save, sender=Invoice)
def issued(sender, instance, raw=False, **kwargs):
    if not raw and instance.status == "issued":
        notify(
            instance.company,
            "invoice_issued",
            f"invoice:{instance.pk}:issued",
            "Invoice issued",
            f"{instance.number} was issued for {instance.currency} {instance.total}.",
            "/billing",
            invoice=instance,
        )


@receiver(post_save, sender=CreditNote)
def credited(sender, instance, raw=False, **kwargs):
    if not raw:
        from .staff_events import workflow_event
        workflow_event(instance.created_by, "credit.issued", instance)
        i = instance.invoice
        notify(
            i.company,
            "credit_issued",
            f"credit:{instance.pk}",
            "Credit note issued",
            f"{instance.number} credits {i.currency} {instance.amount} against {i.number}.",
            "/billing",
            invoice=i,
        )


@receiver(post_save, sender=Payment)
def paid(sender, instance, raw=False, **kwargs):
    if not raw and instance.status == "posted":
        i = instance.invoice
        notify(
            i.company,
            "payment_recorded",
            f"payment:{instance.pk}",
            "Payment recorded",
            f"A payment of {i.currency} {instance.amount} was recorded against {i.number}.",
            "/billing",
            invoice=i,
        )


@receiver(post_save, sender=Quotation)
def quote_changed(sender, instance, raw=False, **kwargs):
    q = instance
    if not raw and q.status in ("sent", "approved", "rejected"):
        event = "quotation_sent" if q.status == "sent" else "quotation_decision"
        notify(
            q.job_equipment.job.company,
            event,
            f"quote:{q.pk}:{q.status}",
            f"Quotation {q.status}",
            f"{q.number} · Version {q.version} is {q.get_status_display().lower()}.",
            "/quotations",
            quotation=q,
        )


@receiver(post_save, sender=JobCompletionCard)
def completed(sender, instance, raw=False, **kwargs):
    if not raw and instance.status == "approved":
        m = instance.job_equipment
        notify(
            m.job.company,
            "service_completed",
            f"completion:{instance.pk}",
            "Service completion recorded",
            f"The completion card for service {m.reference} was approved.",
            "/services",
            job_equipment=m,
        )


def visit_window(visit):
    zone = ZoneInfo(visit.job_equipment.job.region.timezone)
    start = timezone.localtime(visit.scheduled_start, zone)
    end = timezone.localtime(visit.scheduled_end, zone)
    finish = end.strftime("%I:%M %p" if end.date() == start.date() else "%d %B %Y at %I:%M %p")
    return f"{start:%d %B %Y} from {start:%I:%M %p} to {finish} ({zone.key})"


@receiver(post_save, sender=ServiceAppointment)
def appointment_scheduled(sender, instance, created, raw=False, **kwargs):
    if raw or not created or instance.status not in ("planned", "confirmed"):
        return
    machine = instance.job_equipment
    if machine.job.is_historical_import or instance.scheduled_start <= timezone.now():
        return
    purpose = instance.get_purpose_display()
    notify(
        machine.job.company, "appointment_scheduled",
        f"appointment:{instance.pk}:scheduled:{instance.schedule_version}",
        f"{purpose} appointment scheduled",
        f"Your {purpose.lower()} appointment for service {machine.reference} "
        f"is scheduled for {visit_window(instance)}.",
        f"/maintenance?appointment={instance.pk}", appointment=instance,
    )


def customer_visit_changed(before, visit):
    """Only admin edits. Request reviews already send a reschedule decision."""
    machine = visit.job_equipment
    job = machine.job
    active = ("planned", "confirmed")
    now = timezone.now()
    if (job.is_historical_import or visit.actual_arrival or visit.actual_end
            or before.actual_arrival or before.actual_end):
        return
    # Never copy the previous customer's details to a different account.
    same_company = before.job_equipment.job.company_id == job.company_id
    moved = (before.scheduled_start, before.scheduled_end) != (
        visit.scheduled_start, visit.scheduled_end
    )
    new_tech = before.technician_id != visit.technician_id
    if visit.status == "cancelled":
        if before.status not in active or before.scheduled_end <= now or not same_company:
            return
        title = "Appointment cancelled"
        body = (f"Your {before.get_purpose_display().lower()} appointment for service "
                f"{before.job_equipment.reference} on {visit_window(before)} has been cancelled.")
    elif visit.status in active and visit.scheduled_start > now:
        if not (moved or new_tech or before.status != visit.status
                or before.purpose != visit.purpose or before.job_equipment_id != machine.pk):
            return
        title = "Appointment updated"
        body = (f"Your {visit.get_purpose_display().lower()} appointment for service "
                f"{machine.reference} is {visit.get_status_display().lower()} "
                f"for {visit_window(visit)}.")
        if moved and same_company and before.status in active:
            body += f" Previously scheduled for {visit_window(before)}."
        if new_tech and same_company:
            body += " Your technician assignment has changed. See the appointment for details."
    else:
        return
    notify(job.company, "visit_changed",
           f"appointment:{visit.pk}:{visit.status}:{visit.updated_at.isoformat()}:{visit.schedule_version}",
           title, body, f"/maintenance?appointment={visit.pk}", appointment=visit)


@receiver(post_save, sender=ServiceUpdate)
def progress_recorded(sender, instance, created, raw=False, **kwargs):
    if raw or not created or instance.visibility != "customer":
        return
    machine = instance.job_equipment
    message = f"Status: {instance.get_status_display()}"
    if instance.message.strip():
        message += f"\n{instance.message.strip()}"
    notify(
        machine.job.company, "service_progress", f"progress:{instance.pk}",
        f"Service progress updated — {machine.reference}", message,
        "/services", job_equipment=machine,
    )


@receiver(post_save, sender=RescheduleRequest)
def rescheduled(sender, instance, raw=False, **kwargs):
    if not raw and instance.status in ("accepted", "alternative", "rejected"):
        v = instance.appointment
        ref = v.job_equipment.reference
        if instance.status == "alternative":
            title = "Alternative visit date proposed"
            date = instance.alternative_date
            proposed = f"{date:%d %B %Y}" if date else "a new date"
            message = (
                f"We propose {proposed} as the new visit date for service {ref}. "
                "Please review and respond."
            )
        elif instance.status == "accepted":
            title = "Visit rescheduled"
            message = f"Your appointment for service {ref} has been rescheduled to {visit_window(v)}."
        else:
            title = "Reschedule request declined"
            message = (
                f"Your reschedule request for service {ref} has been closed because the work or appointment was cancelled."
                if (v.status == "cancelled" or v.job_equipment.status == "cancelled"
                    or v.job_equipment.job.status == "cancelled") else
                f"Your reschedule request for service {ref} has been declined. "
                "Your existing appointment remains unchanged."
            )
        notify(
            v.job_equipment.job.company,
            "reschedule_decision",
            f"reschedule:{instance.pk}:{instance.status}:{instance.alternative_date}:{v.schedule_version}",
            title,
            message,
            f"/maintenance?request={instance.pk}",
            appointment=v,
        )


@receiver(post_save, sender=GeneratedDocument)
def report_published(sender, instance, raw=False, **kwargs):
    if (
        raw
        or instance.visibility != "customer"
        or instance.status != "ready"
        or not instance.published_at
    ):
        return
    report = instance.inspection_report or instance.completion_card
    if (
        not report
        or getattr(report, "purpose", "customer") != "customer"
        or report.status not in ("approved", "pending_approval")
    ):
        return
    approved = report.status == "approved"
    kind = "Inspection report" if instance.inspection_report_id else "Job completion card"
    state = "approved" if approved else "awaiting approval"
    machine = report.job_equipment
    notify(
        machine.job.company,
        "report_approved" if approved else "report_approval",
        f"{report._meta.model_name}:{report.pk}:{report.status}",
        f"{kind} {state}",
        f"The {kind.lower()} for service {machine.reference}, version {report.version}, is {state}.",
        "/documents",
        job_equipment=machine,
        document=instance,
    )
