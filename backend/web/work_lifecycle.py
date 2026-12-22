"""Work eligibility and cancellation using existing statuses and audit records.

Call the locking helpers inside the transaction that will write the changes.
Machine locks precede appointment locks (and request locks) so cancellation,
scheduling, attendance and rescheduling cannot race each other.
"""
from django.core.exceptions import ValidationError
from django.utils import timezone

from .appointment_schedule import ACTIVE_APPOINTMENT_STATUSES, OPEN_RESCHEDULE_STATUSES
from .models import AuditEvent, JobEquipment, RescheduleRequest, ServiceAppointment, ServiceJob

TERMINAL_JOBS = ("completed", "closed", "cancelled")
TERMINAL_MACHINES = ("completed", "cancelled")


def work_open(machine):
    return (machine.job.status not in TERMINAL_JOBS
            and machine.status not in TERMINAL_MACHINES and not machine.completed_at)


def lock_machine(pk):
    machine = JobEquipment.objects.select_for_update().get(pk=pk)
    # Read the parent again after waiting for the machine lock.
    machine.job = ServiceJob.objects.get(pk=machine.job_id)
    return machine


def lock_job_for_cancellation(pk):
    # Existing operational code (dispatch/completion) locks machine before job.
    list(JobEquipment.objects.select_for_update().filter(job_id=pk).order_by("pk"))
    job = ServiceJob.objects.select_for_update().get(pk=pk)
    # The job lock also serializes adding another machine; include any insert
    # that finished while the first query was waiting.
    list(JobEquipment.objects.select_for_update().filter(job_id=pk).order_by("pk"))
    return job


def check_departures(machines):
    if ServiceAppointment.objects.filter(
        job_equipment__in=machines, status__in=ACTIVE_APPOINTMENT_STATUSES,
        actual_arrival__isnull=False, actual_end__isnull=True,
    ).exists():
        raise ValidationError(
            "A technician is still on site. Record departure before cancelling this work."
        )


def audit_cancel(actor, obj, previous, reason):
    AuditEvent.objects.create(
        actor=actor, action="work.cancellation", model_label=obj._meta.label,
        record_id=str(obj.pk), source="admin",
        changes={"status": {"from": previous, "to": obj.status}, "reason": reason},
    )


def cancel_unstarted(actor, machines, reason):
    """Preserve all actual visits and documents; close only outstanding bookings."""
    from .portal_events import customer_visit_changed
    from .staff_events import visit_changed

    visits = ServiceAppointment.objects.select_for_update().filter(
        job_equipment__in=machines,
        status__in=ACTIVE_APPOINTMENT_STATUSES,
        actual_arrival__isnull=True, actual_end__isnull=True,
    ).order_by("pk")
    for visit in visits:
        # Separate instance for the existing notification helper.
        before = ServiceAppointment.objects.get(pk=visit.pk)
        visit.status = "cancelled"
        visit.schedule_version += 1
        visit.save(update_fields=["status", "schedule_version", "updated_at"])
        audit_cancel(actor, visit, before.status, reason)
        customer_visit_changed(before, visit)
        visit_changed(actor, visit)
    # Close stale open requests even if their underlying visit has already
    # taken place or was previously cancelled. Preserve its actual timestamps.
    for request in RescheduleRequest.objects.select_for_update().filter(
        appointment__job_equipment__in=machines,
        status__in=OPEN_RESCHEDULE_STATUSES,
    ).order_by("pk"):
        previous = request.status
        request.status = "rejected"
        request.reviewed_at = timezone.now()
        request.reviewed_by = actor
        request.decision_notes = reason
        request.save(update_fields=[
            "status", "reviewed_at", "reviewed_by", "decision_notes", "updated_at",
        ])
        audit_cancel(actor, request, previous, reason)
