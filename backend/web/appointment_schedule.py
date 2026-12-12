from .models import AuditEvent, JobEquipment, RescheduleRequest, ServiceAppointment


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


def duplicate_appointment_message(*, machine_id, technician_id, purpose, status, start, end,
                                  appointment_id=None):
    """Call within the transaction that saves the appointment."""
    if (not machine_id or not technician_id or not purpose
            or status not in ACTIVE_APPOINTMENT_STATUSES
            or not start or not end or end <= start):
        return None

    # Serialize competing writes for the same job equipment, even on initial creation.
    JobEquipment.objects.select_for_update().only("pk").get(pk=machine_id)
    conflict_id = (
        ServiceAppointment.objects.filter(
            job_equipment_id=machine_id, technician_id=technician_id, purpose=purpose,
            status__in=ACTIVE_APPOINTMENT_STATUSES,
            scheduled_start__lt=end, scheduled_end__gt=start,
        )
        .exclude(pk=appointment_id)
        .order_by("pk")
        .values_list("pk", flat=True)
        .first()
    )
    if conflict_id is not None:
        return (
            f"Scheduling conflict with appointment #{conflict_id}. "
            "This technician already has an overlapping active appointment for "
            "the same job equipment and purpose. Choose a different time."
        )
    return None
