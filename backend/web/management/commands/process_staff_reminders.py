"""Run periodically, separately from customer email delivery."""
from collections import Counter
from datetime import timedelta
import json
import os
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F, Q
from django.utils import timezone

from web import commercial_alerts, models as m
from web.portal_events import visit_window
from web.staff_events import OPERATIONS, SALES, overdue_details, regional, send, technician
from web.staff_maintenance import coverages, cycle, local_day, waiting


DEFAULTS = {
    "quotation_hours": 48, "expiry_catchup_hours": 168,
    "contract_days": [30, 15, 7], "maintenance_days": [7, 1],
    "assignment_hours": 12, "escalation_hours": 24, "appointment_hours": 24,
    "reschedule_hours": 24, "digest_hour": 0, "overdue_grace_minutes": 0,
}


def intervals():
    try:
        config = json.loads(os.environ.get("STAFF_REMINDER_INTERVALS", "{}"))
    except ValueError as exc:
        raise CommandError("Invalid STAFF_REMINDER_INTERVALS JSON") from exc
    if not isinstance(config, dict) or config.keys() - DEFAULTS.keys():
        raise CommandError("Expected a JSON object with known staff reminder settings")
    values = DEFAULTS | config
    for name, value in values.items():
        if name.endswith("_days"):
            if not isinstance(value, list) or any(type(n) is not int or not 1 <= n <= 3650 for n in value):
                raise CommandError(f"{name} must contain positive day offsets up to 3650")
        else:
            minimum = 0 if name in ("digest_hour", "overdue_grace_minutes") else 1
            if type(value) is not int or not minimum <= value <= 8760:
                raise CommandError(f"Invalid interval for {name}")
    if values["digest_hour"] > 23 or values["assignment_hours"] >= values["escalation_hours"]:
        raise CommandError("Use local hour 0-23 and escalate after the technician reminder")
    return values


class Command(BaseCommand):
    help = "Create staff inbox reminders only. Run every five minutes."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count new reminders without writing.")

    def handle(self, *args, **options):
        self.cfg = intervals()
        self.preview = options["dry_run"]
        self.counts = Counter()
        self.now = timezone.now()
        for region in m.Region.objects.filter(is_active=True):
            self.region = region
            self.today = local_day(region, self.now)
            self.ops = list(regional(region.pk))
            self.amc()
            self.dispatch()
            self.appointments()
            commercial_alerts.commercial(self)
            commercial_alerts.failures(self)
        self.stdout.write(("Would create" if self.preview else "Created") +
                          f" {sum(self.counts.values())} staff notifications")
        for name, count in sorted(self.counts.items()):
            self.stdout.write(f"{name}: {count}")

    def emit(self, obj, event, key, title, message, users=None, audience="ops"):
        if users is None:
            users = self.ops
        if audience:
            key = f"team:{self.region.pk}:{audience}:remind:{key}"
        else:
            key = f"remind:{key}"
        self.counts[event] += send(None, obj, users, event, key, title, message, preview=self.preview)

    def amc(self):
        today = self.today
        dates = [today + timedelta(days=d) for d in self.cfg["contract_days"]]
        contracts = m.AMCContract.objects.filter(
            company__region=self.region, company__is_active=True, start_date__lte=today,
        ).filter(Q(status="active", end_date__in=dates) |
                 Q(status__in=("active", "expired"), end_date=today)).select_related("company")
        for c in contracts:
            days = (c.end_date - today).days
            title = f"AMC {c.contract_number} expires " + (f"in {days} days" if days else "today")
            body = f"{c.company.name} · Contract end date {c.end_date}. Review renewal."
            key = f"expiry:{c.pk}:{c.end_date}:{days}"
            self.emit(c, "amc_expiry", key, title, body)
            # Sales can open the customer record without additional contract permissions.
            sales = regional(self.region.pk, SALES).exclude(pk__in=[u.pk for u in self.ops])
            self.emit(c.company, "amc_expiry", key, title, body, sales, "sales")

        dates = [today + timedelta(days=d) for d in self.cfg["maintenance_days"]]
        for c in coverages(self.region, today).filter(next_service_due_date__in=dates):
            if cycle(c)[0] == "done":
                continue
            due = c.next_service_due_date
            self.emit(c, "amc_due", f"due:{(due-today).days}:{c.pk}:{due}",
                      f"AMC maintenance due {due} · {c.internal_reference}",
                      f"{c.contract.company.name} · {c.equipment}")
        if self.now.astimezone(ZoneInfo(self.region.timezone)).hour < self.cfg["digest_hour"]:
            return
        rows = [f"{c.internal_reference} · {c.contract.company.name} · {(today-c.next_service_due_date).days}d overdue"
                for c, _, _ in waiting(self.region, today)]
        if rows:
            self.emit(self.region, "amc_overdue", f"overdue:{today}",
                      f"{self.region.name} · {len(rows)} overdue AMC visits awaiting assignment",
                      "\n".join(rows[:5]) + (f"\nPlus {len(rows)-5} more" if len(rows) > 5 else ""))

    def machines(self):
        return m.JobEquipment.objects.filter(
            job__region=self.region, job__is_historical_import=False, job__company__is_active=True,
            completed_at=None,
        ).exclude(job__status__in=("completed", "closed", "cancelled")).exclude(
            status__in=("completed", "cancelled")
        )

    def notify_responsible(self, owner, obj, event, key, title, message):
        if not owner or not owner.is_active or not owner.is_staff:
            return
        if owner.is_superuser:
            # This private prefix also hides the alert after superuser access is revoked.
            self.counts[event] += send(
                None, obj, [owner], event, f"fallback:remind:{key}", title, message,
                preview=self.preview,
            )
        elif owner in self.ops:
            self.emit(obj, event, key, title, message, [owner])

    def dispatch(self):
        cutoff = self.now - timedelta(hours=self.cfg["assignment_hours"])
        escalation = self.now - timedelta(hours=self.cfg["escalation_hours"])
        for a in m.JobAssignment.objects.filter(
            job_equipment__in=self.machines(), status="pending", ended_at=None,
            assigned_at__lte=cutoff, responded_at=None,
        ).select_related("technician__user", "job_equipment", "assigned_by"):
            text = f"{a.job_equipment.reference} · {a.get_purpose_display()}"
            self.emit(a, "dispatch_due", f"dispatch:{a.pk}", "Assignment awaiting your response",
                      text, technician(a.technician), None)
            if a.assigned_at <= escalation:
                self.notify_responsible(
                    a.assigned_by, a, "dispatch_late", f"escalate:{a.pk}",
                    "Assignment still unanswered", f"{text} · {a.technician}",
                )

    def appointments(self):
        visits = m.ServiceAppointment.objects.filter(
            job_equipment__in=self.machines(), status__in=("planned", "confirmed"),
            actual_arrival=None, actual_end=None,
        )
        cutoff = self.now - timedelta(hours=self.cfg["reschedule_hours"])
        requests = m.RescheduleRequest.objects.filter(
            appointment__in=visits, appointment_version=F("appointment__schedule_version"),
        ).filter(Q(status="pending", created_at__lte=cutoff) |
                 Q(status="alternative", alternative_accepted_at__lte=cutoff))
        for request in requests.select_related("appointment__job_equipment"):
            stage = "confirm" if request.alternative_accepted_at else "review"
            # The inbox already selects only the latest visit_request shortcut.
            self.emit(request, "visit_request", f"request:{request.pk}:{stage}",
                      "Appointment change awaiting staff review",
                      f"Service {request.appointment.job_equipment.reference} · Please review the request.")

        soon = self.now + timedelta(hours=self.cfg["appointment_hours"])
        late = self.now - timedelta(minutes=self.cfg["overdue_grace_minutes"])
        visits = visits.filter(Q(scheduled_start__gt=self.now, scheduled_start__lte=soon) |
                               Q(scheduled_end__lt=late))
        for v in visits.select_related(
            "assignment__assigned_by", "created_by", "technician__user", "job_equipment__job__region"
        ):
            a = v.assignment
            if a and (a.status not in ("pending", "accepted") or a.ended_at
                      or a.technician_id != v.technician_id or a.job_equipment_id != v.job_equipment_id
                      or a.purpose != ("inspection" if v.purpose == "inspection" else "repair")):
                continue
            users = technician(v.technician)
            event, title = "visit_due", "Upcoming appointment"
            if v.scheduled_end < late:
                event, title = "visit_late", "Appointment overdue"
            key = f"{event}:{v.pk}:{v.schedule_version}:{v.scheduled_start.isoformat()}"
            title = f"{title} · {v.job_equipment.reference}"
            message = visit_window(v)
            if event == "visit_late":
                message = overdue_details(v, message, self.now)
                owner = a.assigned_by if a else v.created_by
                self.notify_responsible(owner, v, event, key, title, message)
            self.emit(v, event, key, title, message, users, None)
