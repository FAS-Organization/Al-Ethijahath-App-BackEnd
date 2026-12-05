from .models import AuditEvent, RescheduleRequest, ServiceAppointment


OPEN_RESCHEDULE_STATUSES = (
    RescheduleRequest.Status.PENDING,
    RescheduleRequest.Status.ALTERNATIVE,
)
SCHEDULE_TIME_FIELDS = ("scheduled_start", "scheduled_end")
ACTIVE_APPOINTMENT_STATUSES = (
    ServiceAppointment.Status.PLANNED,
    ServiceAppointment.Status.CONFIRMED,
    ServiceAppointment.Status.IN_PROGRESS,
)


def record_schedule_change(actor, appointment, previous_times, *, source, request_id=None):
    changes = {
        field: {"from": before.isoformat(), "to": getattr(appointment, field).isoformat()}
        for field, before in zip(SCHEDULE_TIME_FIELDS, previous_times)
    }
    changes["schedule_version"] = appointment.schedule_version
    if request_id is not None:
        changes["reschedule_request_id"] = request_id
    AuditEvent.objects.create(
        actor=actor,
        action="visit.rescheduled",
        model_label=appointment._meta.label,
        record_id=str(appointment.pk),
        changes=changes,
        source=source,
    )
