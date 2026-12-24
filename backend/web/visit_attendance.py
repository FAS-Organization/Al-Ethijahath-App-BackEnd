"""One server-timed visit per appointment. Attendance never approves service work."""
from zoneinfo import ZoneInfo

from django.contrib import admin, messages
from django.core import signing
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import models as m
from .appointment_schedule import ACTIVE_APPOINTMENT_STATUSES, OPEN_RESCHEDULE_STATUSES
from .amc_eligibility import eligible_date, eligible_visit
from .staff_events import regional, send
from .work_lifecycle import lock_machine

SALT = "web.visit-attendance.v1"


def duration(visit):
    if not visit.actual_arrival or not visit.actual_end:
        return None
    seconds = int((visit.actual_end - visit.actual_arrival).total_seconds())
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m {seconds:02d}s"


def technician(user):
    profile = getattr(user, "employee", None)
    if (profile and user.is_active and user.is_staff and user.has_perm("web.view_serviceappointment")
            and user.groups.filter(name="Technician").exists()):
        return profile


def available(profile, visit, now):
    if (not profile or visit.technician_id != profile.pk or not visit.assignment_id
            or visit.actual_end or visit.status not in ACTIVE_APPOINTMENT_STATUSES):
        return None
    assignment = visit.assignment
    machine = visit.job_equipment
    job = machine.job
    purpose = "inspection" if visit.purpose == "inspection" else "repair"
    if (not (profile.global_scope or profile.region_id == job.region_id)
            or not job.region.is_active or job.is_historical_import
            or job.status == "cancelled" or machine.status == "cancelled"
            or assignment.technician_id != profile.pk or assignment.purpose != purpose
            or assignment.job_equipment_id != machine.pk or assignment.status != "accepted"
            or assignment.ended_at):
        return None
    # A completion card may have been approved while the technician was on site.
    if visit.actual_arrival:
        return "departure" if visit.actual_arrival <= now else None
    if (job.status in ("completed", "closed") or machine.status == "completed" or machine.completed_at
            or visit.has_open_request):
        return None
    zone = ZoneInfo(job.region.timezone)
    today = timezone.localdate(now, zone)
    if (timezone.localdate(visit.scheduled_start, zone) <= today <= timezone.localdate(visit.scheduled_end, zone)
            and eligible_date(machine, today, visit.purpose)
            and eligible_visit(machine, visit.scheduled_start, visit.scheduled_end, purpose=visit.purpose)):
        return "arrival"


def button_token(visit, action):
    return signing.dumps([visit.pk, visit.assignment_id, visit.schedule_version, action,
                          visit.updated_at.isoformat()], salt=SALT)


@require_POST
@transaction.atomic
def record(request):
    profile = technician(request.user)
    if not profile:
        raise Http404
    token = request.POST.get("visit", "")
    try:
        pk, assignment_id, version, action, revision = signing.loads(token, salt=SALT)
    except (signing.BadSignature, ValueError, TypeError):
        raise Http404

    target = get_object_or_404(m.ServiceAppointment, pk=pk, technician=profile)
    machine = lock_machine(target.job_equipment_id)
    visit = get_object_or_404(m.ServiceAppointment.objects.select_for_update(),
                              pk=pk, technician=profile, job_equipment=machine)
    destination = redirect("admin:web_serviceappointment_change", visit.pk)
    if (not assignment_id or visit.schedule_version != version or visit.assignment_id != assignment_id
            or visit.updated_at.isoformat() != revision):
        messages.warning(request, "This appointment has changed. Check the current visit details.")
        return destination
    # Lock the same machine and assignment rows as dispatch before checking ownership.
    visit.job_equipment = machine
    visit.assignment = m.JobAssignment.objects.select_for_update().get(pk=assignment_id)
    visit.has_open_request = visit.reschedule_requests.filter(status__in=OPEN_RESCHEDULE_STATUSES).exists()
    now = timezone.now()
    if available(profile, visit, now) != action:
        messages.warning(request, "This action is no longer available for this appointment.")
        return destination

    field = "actual_arrival" if action == "arrival" else "actual_end"
    setattr(visit, field, now)
    visit.save(update_fields=[field, "updated_at"])
    machine = visit.job_equipment
    region = machine.job.region
    changes = {field: now.isoformat(), "assignment": assignment_id, "technician": profile.pk}
    m.AuditEvent.objects.create(actor=request.user, action=f"appointment.{action}", source="admin",
                                model_label=visit._meta.label, record_id=str(pk), changes=changes)
    admin.site.get_model_admin(m.ServiceAppointment).log_change(
        request, visit, f"Recorded {action} at {now.isoformat()}."
    )
    local = timezone.localtime(now, ZoneInfo(region.timezone))
    title = "Technician arrived on site" if action == "arrival" else "Technician left site"
    body = (f"{profile.employee_id} · {visit.get_purpose_display()} · {machine.job.site.name}\n"
            f"{local:%d %b %Y %H:%M:%S} ({region.timezone})")
    if action == "departure":
        body += f"\nTime on site: {duration(visit)}"
    send(request.user, visit, regional(region.pk), "service_progress",
         f"team:{region.pk}:ops:attendance:{pk}:{action}", f"{title} · {machine.reference}", body)
    messages.success(request, f"{action.capitalize()} recorded at {local:%H:%M:%S} ({region.timezone}).")
    return destination
