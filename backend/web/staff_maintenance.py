"""Maintenance cycles use the original due date, never a calculated next date."""
from zoneinfo import ZoneInfo

from django.contrib import admin, messages
from django.db import transaction
from django.db.models import F, Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from . import models as m
from .portal_admin import scoped
from .staff_events import OPERATIONS, change_url


def local_day(region, now=None):
    return timezone.localdate(now, ZoneInfo(region.timezone))


def coverages(region, today):
    machines = m.JobEquipment.objects.filter(
        job__region=region, job__is_historical_import=False,
        job__company_id=F("equipment__company_id"),
    ).exclude(status="cancelled").exclude(job__status="cancelled").select_related(
        "job"
    ).prefetch_related("appointments", "assignments").order_by("-pk")
    return m.AMCEquipmentCoverage.objects.filter(
        contract__company__region=region, contract__company__is_active=True,
        contract__status="active", contract__start_date__lte=today, contract__end_date__gte=today,
        equipment__company_id=F("contract__company_id"), equipment__is_retired=False,
        equipment__current_site__company_id=F("equipment__company_id"),
        equipment__current_site__is_active=True, equipment__current_site__region=region,
        is_active=True, start_date__lte=today, end_date__gte=today,
        next_service_due_date__gte=F("start_date"), next_service_due_date__lte=F("end_date"),
    ).filter(
        next_service_due_date__gte=F("contract__start_date"),
        next_service_due_date__lte=F("contract__end_date"),
    ).select_related("equipment__current_site", "contract__company").prefetch_related(
        Prefetch("jobequipment_set", queryset=machines, to_attr="cycles")
    ).order_by("next_service_due_date", "pk")


def cycle(coverage):
    """Only a dated AMC job or explicitly linked maintenance visit identifies a cycle."""
    due = coverage.next_service_due_date
    candidate = None
    for machine in coverage.cycles:
        if machine.equipment_id != coverage.equipment_id:
            continue
        visits = [v for v in machine.appointments.all() if v.purpose == "maintenance"
                  and v.original_due_date == due and v.status != "cancelled"]
        if not visits and (machine.job.job_type != "amc" or machine.job.requested_date != due):
            continue
        if (machine.status == "completed" or machine.completed_at or
                machine.job.status in ("closed", "completed") or
                any(v.status == "completed" for v in visits)):
            return "done", machine
        repairs = [a for a in machine.assignments.all() if a.purpose == "repair"]
        if any(a.status in ("pending", "accepted") for a in repairs):
            return "assigned", machine
        if candidate is None:
            declined = any(a.status == "declined" for a in repairs)
            candidate = ("reassign" if declined else "assign", machine)
    return candidate or ("create", None)


def waiting(region, today):
    for coverage in coverages(region, today).filter(next_service_due_date__lt=today):
        state, machine = cycle(coverage)
        if state not in ("assigned", "done"):
            yield coverage, state, machine


def allowed(user):
    return user.is_superuser or (
        user.has_perm("web.view_amcequipmentcoverage")
        and user.groups.filter(name__in=OPERATIONS).exists()
        and not user.groups.filter(name="Technician").exists()
    )


def can_create(user):
    return user.has_perms(("web.add_servicejob", "web.add_jobequipment", "web.assign_technician"))


def action(user, coverage, state, machine):
    from .staff_forms import task_available
    if state == "create":
        if can_create(user):
            return "Create maintenance job", reverse(
                "staff-amc-plan", args=[coverage.pk, coverage.next_service_due_date]
            )
    elif user.has_perm("web.view_jobequipment") and scoped(
        m.JobEquipment.objects.all(), user
    ).filter(pk=machine.pk).exists():
        if state in ("assign", "reassign") and task_available(user, "assign", machine):
            return ("Reassign technician" if state == "reassign" else "Assign technician",
                    reverse("portal-workflow", args=["assign", machine.pk], query={"purpose": "repair"}))
        return "View service", change_url(m.JobEquipment, machine.pk)
    return None


def maintenance_action(user, obj):
    region = obj.contract.company.region
    if region and region.is_active and allowed(user):
        coverage = coverages(region, local_day(region)).filter(pk=obj.pk).first()
        if coverage:
            return action(user, coverage, *cycle(coverage))


@require_GET
def overdue(request, pk):
    if not allowed(request.user):
        raise Http404
    region = get_object_or_404(scoped(m.Region.objects.filter(is_active=True), request.user), pk=pk)
    today = local_day(region)
    rows = [(c, (today - c.next_service_due_date).days, action(request.user, c, state, machine))
            for c, state, machine in waiting(region, today)]
    return render(request, "admin/staff_maintenance.html", {
        **admin.site.each_context(request), "title": f"Overdue AMC maintenance · {region.name}",
        "rows": rows,
    })


@require_http_methods(["GET", "POST"])
@transaction.atomic
def plan(request, pk, due):
    user = request.user
    if not allowed(user) or not can_create(user):
        raise Http404
    # Lock the base row separately because scoped() can add DISTINCT on PostgreSQL.
    obj = get_object_or_404(m.AMCEquipmentCoverage.objects.select_for_update(), pk=pk)
    region = get_object_or_404(scoped(m.Region.objects.filter(is_active=True), user),
                               pk=obj.contract.company.region_id)
    c = get_object_or_404(coverages(region, local_day(region)), pk=pk)
    if str(c.next_service_due_date) != due:
        raise Http404
    state, machine = cycle(c)
    if machine:
        current = action(user, c, state, machine)
        return redirect(current[1] if current else change_url(type(c), pk))
    if request.method == "GET":
        return render(request, "admin/staff_maintenance.html", {
            **admin.site.each_context(request), "title": "Create maintenance job", "coverage": c,
        })
    job = m.ServiceJob(
        created_by=user, company=c.contract.company, site=c.equipment.current_site, region=region,
        job_type="amc", description=f"AMC maintenance · {c.internal_reference}",
        requested_date=c.next_service_due_date, status="open",
    )
    job.full_clean()
    job.save()
    machine = m.JobEquipment(job=job, equipment=c.equipment, suffix="A", amc_coverage=c,
                             created_by=user, planned_work=job.description)
    machine.full_clean()
    machine.save()
    m.AuditEvent.objects.create(actor=user, action="amc.maintenance_created", source="admin",
                                model_label=machine._meta.label, record_id=str(machine.pk),
                                changes={"coverage": pk, "due": due, "job": job.pk})
    messages.success(request, f"Created service {machine.reference}. Choose a technician.")
    return redirect(reverse("portal-workflow", args=["assign", machine.pk], query={"purpose": "repair"}))
