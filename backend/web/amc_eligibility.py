"""Eligibility for new AMC work, not a change to maintenance-cycle dates.

Coverage belongs to individual machines; parent jobs can combine contracts.
Dates are interpreted in the job's region. A past requested due date can
remain an overdue cycle identifier; it does not authorize an expired visit.
"""
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.utils import timezone

from . import models as m

ACTIVE_VISITS = ("planned", "confirmed", "in_progress")
CLOSED_JOBS = ("completed", "closed", "cancelled")
CLOSED_MACHINES = ("completed", "cancelled")
MESSAGE = "Choose equipment with eligible AMC coverage for this site and maintenance date."


def local_day(region, when=None):
    return timezone.localdate(when, timezone=ZoneInfo(region.timezone))


def planning_day(region, requested=None):
    today = local_day(region)
    return max(today, requested) if requested else today


def coverage_rows(requested=None, *, region=None, start=None, end=None):
    """Eligible coverage for planning, or for the explicit local visit window."""
    rows = m.AMCEquipmentCoverage.objects.filter(
        is_active=True, contract__status="active",
        contract__company__is_active=True, contract__company__region__is_active=True,
        equipment__is_retired=False, equipment__current_site__is_active=True,
        equipment__company_id=F("contract__company_id"),
        equipment__current_site__company_id=F("equipment__company_id"),
        equipment__current_site__region_id=F("contract__company__region_id"),
    )
    regions = [region] if region is not None else m.Region.objects.filter(is_active=True)
    dates = Q(pk__in=[])
    for item in regions:
        first = start or planning_day(item, requested)
        last = end or first
        dates |= Q(
            contract__company__region_id=item.pk,
            start_date__lte=first, end_date__gte=last,
            contract__start_date__lte=first, contract__end_date__gte=last,
        )
    return rows.filter(dates)


def for_job(job, *, start=None, end=None):
    return coverage_rows(job.requested_date, region=job.region, start=start, end=end).filter(
        contract__company_id=job.company_id, equipment__current_site_id=job.site_id,
    )


def matches_site(job, equipment):
    return job.company_id == equipment.company_id and job.site_id == equipment.current_site_id


def requires_coverage(machine, purpose=None, *, job=None):
    job = job or machine.job
    return job.job_type == "amc" or (purpose == "maintenance" and bool(machine.amc_coverage_id))


def eligible_machine(machine, *, job=None, start=None, end=None, require_coverage=False):
    job = job or machine.job
    if not matches_site(job, machine.equipment) or machine.equipment.is_retired:
        return False
    if job.job_type != "amc" and not require_coverage:
        return True
    return bool(machine.amc_coverage_id and for_job(job, start=start, end=end).filter(
        pk=machine.amc_coverage_id, equipment_id=machine.equipment_id,
    ).exists())


def visit_days(job, start, end):
    return local_day(job.region, start), local_day(job.region, end)


def eligible_date(machine, date, purpose=None):
    if not requires_coverage(machine, purpose):
        return True
    return eligible_machine(machine, start=date, end=date, require_coverage=True)


def eligible_visit(machine, start, end, *, job=None, purpose=None):
    job = job or machine.job
    if not requires_coverage(machine, purpose, job=job):
        return True
    if not start or not end:
        return False
    first, last = visit_days(job, start, end)
    return eligible_machine(machine, job=job, start=first, end=last, require_coverage=True)


def open_visits(machine):
    # Never invalidate past/attended visits as a side effect of planning new work.
    if not machine.pk:
        return m.ServiceAppointment.objects.none()
    return machine.appointments.filter(
        status__in=ACTIVE_VISITS, actual_arrival__isnull=True, actual_end__isnull=True,
        scheduled_end__gte=timezone.now(),
    )


def eligible_dispatch(machine, purpose=None):
    visits = open_visits(machine)
    if purpose == "inspection":
        visits = visits.filter(purpose="inspection")
    elif purpose == "repair":
        visits = visits.exclude(purpose="inspection")
    windows = list(visits.values_list("scheduled_start", "scheduled_end", "purpose"))
    if windows:
        return all(eligible_visit(machine, start, end, purpose=visit_purpose)
                   for start, end, visit_purpose in windows)
    return machine.job.job_type != "amc" or eligible_machine(machine)


def changed(instance, fields):
    return instance._state.adding or not type(instance).objects.filter(
        pk=instance.pk, **{name: getattr(instance, name) for name in fields}
    ).exists()


def validate_job(job):
    fields = ("company_id", "site_id", "region_id", "job_type", "requested_date")
    if not all(getattr(job, name) for name in fields[:3]):
        return
    # Unrelated edits, cancellation and history remain possible.
    original = None if job._state.adding else m.ServiceJob.objects.filter(pk=job.pk).first()
    reopening = bool(original and original.status in CLOSED_JOBS and job.status not in CLOSED_JOBS)
    if not changed(job, fields) and not reopening:
        return
    if job.job_type == "amc" and not for_job(job).exists():
        raise ValidationError({"site": "This site has no eligible AMC-covered equipment for the intended maintenance date."})
    if original:
        for machine in job.machines.select_related("equipment", "job").all():
            # Completed equipment must not silently be reparented by a job edit.
            if original.site_id != job.site_id or original.company_id != job.company_id:
                if not matches_site(job, machine.equipment):
                    raise ValidationError({"site": "Existing job equipment belongs to a different site. Create a separate job instead."})
            if machine.status in CLOSED_MACHINES or machine.completed_at:
                continue
            if job.job_type == "amc" and (
                not eligible_machine(machine, job=job)
                or any(not eligible_visit(machine, v.scheduled_start, v.scheduled_end, job=job, purpose=v.purpose)
                       for v in open_visits(machine))
            ):
                raise ValidationError({"job_type": "Existing equipment or scheduled visits are not eligible for the selected AMC job details."})


def validate_job_equipment(machine):
    if not machine.job_id or not machine.equipment_id:
        return
    identity = ("job_id", "equipment_id", "amc_coverage_id")
    if not changed(machine, identity):
        return
    job, equipment = machine.job, machine.equipment
    if not matches_site(job, equipment):
        raise ValidationError({"equipment": "Choose equipment belonging to the job site."})
    if equipment.is_retired:
        raise ValidationError({"equipment": "Retired equipment cannot be added to new work."})
    if job.job_type != "amc":
        # Ordinary repair does not need coverage, but changing a link must not
        # invalidate an already planned AMC maintenance visit.
        if machine.amc_coverage_id and any(
            not eligible_visit(machine, v.scheduled_start, v.scheduled_end, purpose=v.purpose)
            for v in open_visits(machine).filter(purpose="maintenance")
        ):
            raise ValidationError({"amc_coverage": "Coverage must also be valid for existing scheduled visits."})
        return
    choices = for_job(job).filter(equipment=equipment)
    if not machine.amc_coverage_id:
        ids = list(choices.values_list("pk", flat=True)[:2])
        if len(ids) == 1:
            machine.amc_coverage_id = ids[0]
        else:
            raise ValidationError({"amc_coverage": MESSAGE if not ids else "Select the applicable AMC coverage."})
    if not eligible_machine(machine):
        raise ValidationError({"amc_coverage": MESSAGE})
    if any(not eligible_visit(machine, v.scheduled_start, v.scheduled_end, purpose=v.purpose) for v in open_visits(machine)):
        raise ValidationError({"amc_coverage": "Coverage must also be valid for existing scheduled visits."})


def validate_appointment(visit):
    if not visit.job_equipment_id or visit.status not in ACTIVE_VISITS:
        return
    machine = visit.job_equipment
    if not requires_coverage(machine, visit.purpose):
        return
    fields = ("job_equipment_id", "purpose", "scheduled_start", "scheduled_end",
              "technician_id", "assignment_id", "status")
    if not changed(visit, fields):
        return
    if not visit._state.adding and not changed(visit, fields[:-1]):
        if m.ServiceAppointment.objects.filter(pk=visit.pk, actual_arrival__isnull=False).exists():
            # Let staff finish attendance already underway even if coverage
            # changes later. Rebooking the same record still requires eligibility.
            return
    if visit.scheduled_start and visit.scheduled_end and not eligible_visit(
        machine, visit.scheduled_start, visit.scheduled_end, purpose=visit.purpose,
    ):
        raise ValidationError({"scheduled_start": MESSAGE})
