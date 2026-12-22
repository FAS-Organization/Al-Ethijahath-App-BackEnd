"""Find outstanding appointments without changing their booking or attendance."""
from django.contrib import admin
from django.utils import timezone

from . import models as m
from .portal_events import visit_window


def can_update(user, groups=None):
    if not user.is_active or not user.is_staff or not user.has_perm("web.change_serviceappointment"):
        return False
    if user.is_superuser:
        return True
    if groups is None:
        groups = set(user.groups.values_list("name", flat=True))
    return "Technician" not in groups and bool(groups.intersection(("Manager", "Admin")))


def outstanding(row):
    # A replacement may itself have declined before the appointment was edited.
    ids = set()
    machine = row.job_equipment
    purpose = row.purpose
    while (row and row.pk not in ids and row.job_equipment_id == machine.pk
           and row.purpose == purpose):
        ids.add(row.pk)
        row = row.previous_assignment
    return machine.appointments.filter(
        assignment_id__in=ids, status__in=("planned", "confirmed"),
        purpose__in=("inspection",) if purpose == "inspection" else ("repair", "maintenance"),
        scheduled_end__gt=timezone.now(), actual_arrival=None, actual_end=None,
        job_equipment__completed_at=None, job_equipment__job__is_historical_import=False,
    ).exclude(job_equipment__status__in=("completed", "cancelled")).exclude(
        job_equipment__job__status__in=("completed", "closed", "cancelled")
    ).select_related("job_equipment__job__region").order_by("scheduled_start", "pk")


def warnings_for(request, machine, escalation):
    from .portal_admin import scoped

    if not can_update(request.user):
        return
    for purpose in m.JobAssignment.Purpose.values:
        if escalation and escalation.purpose != purpose:
            continue
        rows = machine.assignments.filter(purpose=purpose)
        row = rows.filter(status__in=("pending", "accepted")).first()
        if not row:
            row = rows.filter(status="declined", replacement_assignment=None).order_by("-pk").first()
        if row:
            for visit in scoped(outstanding(row), request.user):
                if admin.site.get_model_admin(type(visit)).has_change_permission(request, visit):
                    yield {
                        "purpose": purpose, "visit": visit, "window": visit_window(visit),
                        "current": row.technician_id if row.status != "declined" else "",
                    }


def needs_update(request, note, visit):
    key = note.event_key.split(":")
    if len(key) != 5 or not key[3].isdigit() or key[4] != str(visit.pk):
        return False
    row = m.JobAssignment.objects.filter(
        pk=key[3], assigned_by=request.user, status="accepted", ended_at=None,
        job_equipment_id=visit.job_equipment_id,
    ).first()
    return bool(row and row.previous_assignment_id and
                admin.site.get_model_admin(type(visit)).has_change_permission(request, visit)
                and outstanding(row.previous_assignment).filter(pk=visit.pk).exists())
