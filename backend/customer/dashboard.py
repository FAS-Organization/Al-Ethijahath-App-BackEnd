from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, Exists, Max, OuterRef, Prefetch, Subquery
from django.db.models.functions import TruncMonth
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from web.models import JobEquipment, Quotation, RescheduleRequest, ServiceAppointment, ServiceUpdate
from .documents import archive
from .notices import notices_for
from .pending_actions import customer_actions, issued_balances
from .permissions import IsCustomer
from .records import charges_for, effective_coverage


def active_jobs(company):
    # Load only open work. Keep a job with no machines distinct from one
    # whose machines have all been completed or cancelled.
    latest = ServiceUpdate.objects.filter(
        job_equipment_id=OuterRef("pk"), visibility="customer"
    ).order_by("-event_at", "-pk")
    machines = JobEquipment.objects.exclude(status__in=["completed", "cancelled"]).annotate(
        last_update=Subquery(latest.values("event_at")[:1])
    ).select_related("equipment__equipment_type").prefetch_related(
        Prefetch("quotations", queryset=Quotation.objects.filter(status="approved"),
                 to_attr="approved_quotes")
    )
    jobs = company.jobs.exclude(status__in=["closed", "completed", "cancelled"]).annotate(
        has_machines=Exists(JobEquipment.objects.filter(job_id=OuterRef("pk")))
    ).select_related("site").prefetch_related(
        Prefetch("machines", queryset=machines, to_attr="open_machines")
    ).order_by("-pk")
    for job in jobs:
        if not job.has_machines:
            yield {
                "id": str(job.pk), "equipment": "", "site": job.site.name,
                "status": job.status, "damage": job.description, "work": "",
                "updatedAt": job.created_at,
            }
        for machine in job.open_machines:
            yield {
                "id": machine.reference,
                "equipment": machine.equipment_snapshot.get("equipment_type", machine.equipment.equipment_type.name),
                "site": job.site.name,
                "status": machine.status,
                "damage": machine.reported_issue,
                "work": machine.approved_quotes[0].customer_summary if machine.approved_quotes else "",
                "updatedAt": machine.last_update or job.created_at,
            }


@api_view(["GET"])
@permission_classes([IsCustomer])
def dashboard(request):
    c = request.user.customer_company
    tz = ZoneInfo(c.region.timezone if c.region_id else "Asia/Riyadh")
    today = timezone.localdate(timezone=tz)
    issued = list(issued_balances(c))
    actions = customer_actions(c, issued=issued)
    covered = set(effective_coverage(c).values_list("equipment_id", flat=True))
    completed = JobEquipment.objects.filter(job__company=c, completed_at__isnull=False)
    last = {
        equipment_id: timezone.localdate(latest, timezone=tz)
        for equipment_id, latest in completed.values("equipment_id").annotate(
            latest=Max("completed_at")
        ).values_list("equipment_id", "latest")
    }
    months = []
    for back in range(5, -1, -1):
        year, idx = divmod(today.year * 12 + today.month - 1 - back, 12)
        months.append(today.replace(year=year, month=idx + 1, day=1))
    start = timezone.make_aware(datetime.combine(months[0], time.min), tz)
    counts = {
        month.date(): count
        for month, count in completed.filter(completed_at__gte=start).annotate(
            month=TruncMonth("completed_at", tzinfo=tz)
        ).values("month").annotate(count=Count("pk")).values_list("month", "count")
    }
    history = [{"month": month.strftime("%b"), "completed": counts.get(month, 0)} for month in months]

    def minor(x):
        return int(Decimal(x) * 100)

    pending = RescheduleRequest.objects.filter(
        appointment_id=OuterRef("pk"), status__in=["pending", "alternative"]
    )
    from web.work_lifecycle import TERMINAL_JOBS, TERMINAL_MACHINES
    upcoming = ServiceAppointment.objects.annotate(has_pending=Exists(pending)).filter(
        job_equipment__job__company=c,
        status__in=["planned", "confirmed"],
        scheduled_start__gt=timezone.now(), actual_arrival=None, actual_end=None,
        job_equipment__completed_at=None,
    ).exclude(job_equipment__job__status__in=TERMINAL_JOBS).exclude(
        job_equipment__status__in=TERMINAL_MACHINES,
    )
    return Response(
        {
            "companyName": c.name,
            "currency": c.region.currency if c.region_id else "SAR",
            "pending_actions": list(actions.values()),
            "equipment": [
                {
                    "id": e.pk,
                    "name": str(e),
                    "model": e.model_name,
                    "site": e.current_site.name if e.current_site_id else "",
                    "coverage": "AMC" if e.pk in covered else "Non-AMC",
                    "status": "Retired" if e.is_retired else "In service",
                    "lastService": last.get(e.pk),
                }
                for e in c.equipment.select_related("current_site", "equipment_type")
            ],
            "activeJobs": list(active_jobs(c)),
            "serviceActivity": history,
            "appointments": [
                {
                    "id": v.pk,
                    "equipment": str(v.job_equipment.equipment),
                    "site": v.job_equipment.job.site.name,
                    "startsAt": v.scheduled_start,
                    "status": v.get_status_display(),
                    "reschedulePending": v.has_pending,
                }
                for v in upcoming.select_related(
                    "job_equipment__job__site", "job_equipment__equipment__equipment_type"
                ).order_by("scheduled_start")
            ],
            "quotations": [
                {
                    "id": q.number,
                    "job": q.job_equipment.reference,
                    "title": q.customer_summary,
                    "currency": q.currency,
                    "totalMinor": minor(q.total),
                }
                for q in Quotation.objects.filter(
                    job_equipment__job__company=c, status="sent",
                    pk__in=[pk for kind, pk in actions if kind == "quotation"],
                ).select_related("job_equipment").order_by("-version")
            ],
            "pendingServiceCharges": charges_for(c),
            "invoices": [
                {
                    "id": i["number"],
                    "description": invoice.job.description,
                    "currency": i["currency"],
                    "totalMinor": minor(i["total"]),
                    "paidMinor": minor(i["amount_paid"]),
                    "creditMinor": minor(i["amount_credited"]),
                    "balanceMinor": minor(i["balance_due"]),
                    "dueDate": i["due_date"],
                    "overdue": i["is_overdue"],
                }
                for invoice, i in issued
                if invoice.job.company_id == c.pk
            ],
            "documents": [
                {
                    "id": d["id"],
                    "title": d["title"],
                    "job": d.get("reference"),
                    "type": d["type"],
                    "issuedOn": d["date"],
                    "url": d["file_url"],
                }
                for d in archive(c)
            ],
            "notifications": [
                {
                    "id": n["id"],
                    "title": n["title"],
                    "message": n["message"],
                    "read": bool(n["read_at"]),
                    "tone": "warning" if n["requires_action"] else "normal",
                }
                for n in notices_for(c, actions)
            ],
        }
    )
