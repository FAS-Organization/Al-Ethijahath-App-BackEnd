import logging
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from smtplib import SMTPException
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from customer.documents import pdfs
from customer.notices import can_email, notify
from customer.pdf import render_pdf
from web.failure_alerts import generating, mail_result, report_failures
from web.models import (
    AMCContract,
    AMCMonthlySummary,
    Invoice,
    NotificationDelivery,
    QuoteEmailRequest,
    Quotation,
    ReminderOccurrence,
    ReminderPolicy,
    ServiceAppointment,
)


logger = logging.getLogger(__name__)


def current_decision(note, visit):
    # Existing queue keys encode request ID, decision, alternative date and version.
    parts = note.event_key.split(":")
    if len(parts) != 5 or parts[0] != "reschedule" or not parts[1].isascii() or not parts[1].isdigit():
        return False
    if len(parts[1]) > 18:
        return False
    request = visit.reschedule_requests.filter(pk=int(parts[1])).first()
    if not request or parts[2:] != [request.status, str(request.alternative_date), str(visit.schedule_version)]:
        return False
    if request.status == "alternative":
        zone = ZoneInfo(visit.job_equipment.job.region.timezone)
        return bool(request.appointment_version == visit.schedule_version
                    and not request.alternative_accepted_at and request.alternative_date
                    and request.alternative_date > timezone.localdate(timezone=zone))
    if visit.scheduled_start <= timezone.now():
        return False
    if request.status == "rejected":
        return (request.appointment_version == visit.schedule_version
                and not visit.reschedule_requests.filter(pk__gt=request.pk).exists())
    return request.status == "accepted"


def eligible(note):
    if note.quotation_id and note.event_type in ("quotation_reminder", "quotation_sent"):
        return note.quotation.status == "sent" and not note.quotation.is_expired
    if note.event_type == "payment_overdue":
        return bool(note.invoice_id and note.invoice.company.account_holder_id == note.recipient_id
                    and note.invoice.is_overdue)
    if note.event_type not in ("upcoming_service", "appointment_scheduled", "visit_changed", "reschedule_decision"):
        return True
    if not note.appointment_id:
        return False
    visit = note.appointment
    if (visit.actual_arrival or visit.actual_end or visit.job_equipment.job.is_historical_import
            or visit.job_equipment.job.company.account_holder_id != note.recipient_id):
        return False
    if note.event_type in ("appointment_scheduled", "visit_changed"):
        if not note.event_key.endswith(f":{visit.schedule_version}"):
            return False
        # Technician/status edits may leave the schedule version unchanged.
        if note.recipient.notifications.filter(
            appointment=visit, event_type="visit_changed", pk__gt=note.pk,
        ).exists():
            return False
        if note.event_type == "visit_changed" and note.event_key.startswith(f"appointment:{visit.pk}:cancelled:"):
            return visit.status == "cancelled"
    from web.work_lifecycle import work_open
    if not work_open(visit.job_equipment) or visit.status not in ("planned", "confirmed"):
        return False
    if note.event_type == "reschedule_decision":
        return current_decision(note, visit)
    if visit.scheduled_start <= timezone.now():
        return False
    if note.event_type == "upcoming_service":
        return ReminderOccurrence.objects.filter(
            notification=note, appointment=visit, appointment_version=visit.schedule_version,
            status="processed",
        ).exists()
    return True


@contextmanager
def isolate(errors, stage, record=None):
    """Continue independent work, then fail the command for scheduler monitoring."""
    try:
        yield
    except Exception:
        if errors is None:
            raise
        logger.exception("Portal worker failed in %s (record %s)", stage, record)
        errors[stage] += 1


def due_period(policy, start, today):
    delta = (today - start).days - policy.days_offset
    if delta < 0:
        return None
    interval = policy.repeat_interval_days
    return start + timedelta(
        days=policy.days_offset + (delta // interval * interval if interval else 0)
    )


def reminders(errors=None):
    for policy in ReminderPolicy.objects.filter(
        is_enabled=True, region__is_active=True
    ).select_related("region"):
        with isolate(errors, "policy", policy.pk):
            policy_reminders(policy, errors)


def policy_reminders(policy, errors):
    tz = ZoneInfo(policy.region.timezone)
    today = timezone.localdate(timezone=tz)
    if policy.reminder_type == "payment_overdue":
        rows = Invoice.objects.filter(region=policy.region, status="issued", due_date__lt=today)
    elif policy.reminder_type == "upcoming_service":
        from web.work_lifecycle import TERMINAL_JOBS, TERMINAL_MACHINES
        rows = ServiceAppointment.objects.filter(
            job_equipment__job__region=policy.region,
            status__in=["planned", "confirmed"],
            scheduled_start__gt=timezone.now(), actual_arrival=None, actual_end=None,
            job_equipment__completed_at=None,
        ).exclude(job_equipment__job__status__in=TERMINAL_JOBS).exclude(
            job_equipment__status__in=TERMINAL_MACHINES,
        )
    else:
        rows = Quotation.objects.filter(
            region=policy.region, status="sent", expires_at__gt=timezone.now()
        )
    for obj in rows.iterator():
        with isolate(errors, "reminder", obj.pk):
            queue_reminder(policy, obj, tz, today)


def queue_reminder(policy, obj, tz, today):
    if isinstance(obj, Invoice):
        if obj.balance_due <= 0:
            return
        c, anchor, kind, event = obj.company, obj.due_date, "invoice", "payment_overdue"
        text = f"{obj.number} has {obj.currency} {obj.balance_due} outstanding."
        title, dest = "Overdue invoice reminder", "/billing"
    elif isinstance(obj, Quotation):
        c, anchor, kind, event = (
            obj.job_equipment.job.company,
            timezone.localdate(obj.sent_at, timezone=tz),
            "quotation",
            "quotation_reminder",
        )
        title, dest, text = (
            "Quotation awaiting a decision",
            "/quotations",
            f"Review quotation {obj.number} before its expiry.",
        )
    else:
        c, anchor, kind, event = (
            obj.job_equipment.job.company,
            timezone.localdate(obj.scheduled_start, timezone=tz),
            "appointment",
            "upcoming_service",
        )
        title, dest, text = (
            "Upcoming service visit",
            f"/maintenance?appointment={obj.pk}",
            f"Visit for {obj.job_equipment.reference} is scheduled for {anchor}.",
        )
    period = due_period(policy, anchor, today)
    if kind == "quotation" and today == timezone.localdate(
        obj.expires_at, timezone=tz
    ) - timedelta(days=1):
        period = today
    if period is None:
        return
    version = getattr(obj, "schedule_version", None)
    key = f"reminder:{policy.pk}:{kind}:{obj.pk}:{version}:{period}"
    with transaction.atomic():
        occ, _ = ReminderOccurrence.objects.get_or_create(
            occurrence_key=key,
            defaults={
                "policy": policy,
                kind: obj,
                "appointment_version": version,
                "scheduled_at": datetime.combine(period, time.min, tzinfo=tz),
            },
        )
        occ = ReminderOccurrence.objects.select_for_update().get(pk=occ.pk)
        if occ.status == "pending":
            note = notify(c, event, key, title, text, dest, **{kind: obj})
            occ.notification, occ.status, occ.processed_at = (
                note,
                "processed" if note else "cancelled",
                timezone.now(),
            )
            occ.save(update_fields=["notification", "status", "processed_at"])


def monthly(errors=None):
    for contract in AMCContract.objects.exclude(status="draft").select_related("company__region"):
        with isolate(errors, "contract", contract.pk):
            contract_months(contract, errors)


def contract_months(contract, errors):
    c = contract.company
    tz = ZoneInfo(c.region.timezone if c.region_id else "Asia/Riyadh")
    current_month = timezone.localdate(timezone=tz).replace(day=1)
    last_month = min(current_month - timedelta(days=1), contract.end_date)
    start = contract.start_date.replace(day=1)
    published = set(
        contract.monthly_summaries.filter(published_at__isnull=False).values_list(
            "month_start", flat=True
        )
    )
    while start <= last_month:
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        if start not in published:
            with isolate(errors, "summary", f"{contract.pk}/{start}"):
                publish_month(contract, c, tz, start, end)
        start = end


@report_failures
def publish_month(contract, c, tz, start, end):
    with transaction.atomic():
        snapshot, _ = AMCMonthlySummary.objects.get_or_create(contract=contract, month_start=start)
        snapshot = AMCMonthlySummary.objects.select_for_update().get(pk=snapshot.pk)
        if snapshot.published_at:
            return
        visits = []
        for v in ServiceAppointment.objects.filter(
            job_equipment__amc_coverage__contract=contract,
            job_equipment__job__company=c,
            status="completed",
            purpose="maintenance",
        ).select_related("job_equipment__equipment", "job_equipment__job__site"):
            when = timezone.localdate(v.actual_end or v.scheduled_end, timezone=tz)
            if start <= when < end:
                m = v.job_equipment
                visits.append(
                    {
                        "id": v.pk,
                        "date": when.isoformat(),
                        "reference": m.reference,
                        "site": m.job.site.name,
                        "equipment": {
                            "id": m.equipment_id,
                            "name": str(m.equipment),
                            "asset": m.equipment.customer_asset_number,
                        },
                    }
                )
        snapshot.visits = visits
        snapshot.summary = f"{len(visits)} completed maintenance visits for {contract.contract_number} in {start:%B %Y}."
        table = [["Date", "Site", "Equipment", "Reference"]] + [
            [v["date"], v["site"], v["equipment"]["name"], v["reference"]] for v in visits
        ]
        with generating(contract, c.region_id, f"AMC summary {start:%Y-%m}"):
            snapshot.file.save(
                "monthly-summary.pdf",
                ContentFile(render_pdf(
                    "AMC monthly summary", [c.name, snapshot.summary], table, kind="amc",
                    context={"customer": c.name, "number": contract.contract_number,
                             "period": start.strftime("%B %Y"), "summary": snapshot.summary},
                )),
                save=False,
            )
            snapshot.published_at = timezone.now()
            snapshot.save()
        notify(
            c,
            "amc_summary",
            f"amc-summary:{snapshot.pk}",
            "Your monthly AMC summary",
            snapshot.summary,
            "/maintenance",
        )


def send_quote(pk):
    with transaction.atomic():
        row = (
            QuoteEmailRequest.objects.select_for_update(of=("self",))
            .select_related("document__quotation__job_equipment__job__company__account_holder")
            .get(pk=pk)
        )
        if (
            row.sent_at
            or row.cancelled_at
            or row.attempts >= 5
            or (row.last_attempt_at and row.last_attempt_at > timezone.now() - timedelta(minutes=5))
        ):
            return
        q = row.document.quotation
        if not q:
            return
        c = q.job_equipment.job.company
        if not (
            c.is_active
            and c.account_holder.is_active
            and c.account_holder.email.lower() == row.recipient.lower()
            and q.status == "sent"
            and not q.is_expired
            and pdfs(c).filter(pk=row.document_id).exists()
        ):
            row.cancelled_at = timezone.now()
            row.save(update_fields=["cancelled_at"])
            return
        row.attempts += 1
        row.last_attempt_at = timezone.now()
        try:
            message = EmailMessage(
                f"Quotation {q.number} · Version {q.version}",
                "Reply from your registered address with your name, role and acceptance. Copy your purchasing contact or authorized approver. "
                "Attach a purchase order if one was issued, or state that your company does not issue one. Sales will verify your reply.",
                settings.DEFAULT_FROM_EMAIL,
                [row.recipient],
                headers={"Message-ID": f"<quote-{row.pk}@alethijahath.com>"},
            )
            with row.document.file.open("rb") as handle:
                message.attach(
                    f"{row.document.document_number}.pdf", handle.read(), "application/pdf"
                )
            if message.send():
                row.sent_at = timezone.now()
        except (SMTPException, OSError):
            pass
        row.save(update_fields=["attempts", "last_attempt_at", "sent_at"])
        mail_result(row)


def send_notice(pk):
    with transaction.atomic():
        row = NotificationDelivery.objects.select_for_update().get(pk=pk)
        if (
            row.status not in ("pending", "failed")
            or row.attempt_count >= 5
            or (row.next_retry_at and row.next_retry_at > timezone.now())
        ):
            return
        n = row.notification
        c = getattr(n.recipient, "customer_company", None)
        if (
            not c
            or not c.is_active
            or not n.recipient.is_active
            or row.destination != n.recipient.email
            or not eligible(n)
            or not can_email(c, n.event_type)
        ):
            row.status = "cancelled"
        else:
            body = n.message
            if n.event_type == "payment_overdue":
                # Preserve the original notification as history. Recalculate on every retry.
                invoice = n.invoice
                balance = invoice.balance_due
                if balance <= 0:
                    row.status = "cancelled"
                    row.save(update_fields=["status", "updated_at"])
                    return
                body = f"{invoice.number} has {invoice.currency} {balance:.2f} outstanding."
            row.attempt_count += 1
            row.last_attempt_at = timezone.now()
            try:
                count = EmailMessage(
                    n.title,
                    body,
                    settings.DEFAULT_FROM_EMAIL,
                    [row.destination],
                    headers={"Message-ID": f"<portal-{row.pk}@alethijahath.com>"},
                ).send()
            except (SMTPException, OSError):
                count = 0
            row.status = "sent" if count else "failed"
            row.sent_at = timezone.now() if count else None
            row.next_retry_at = (
                None if count else timezone.now() + timedelta(minutes=5 * row.attempt_count)
            )
        row.save()
        mail_result(row)


class Command(BaseCommand):
    help = "Generate per-visit, invoice and quotation reminders, publish monthly AMC summaries and deliver queued email."

    def handle(self, *args, **options):
        errors = defaultdict(int)
        for name, stage in (("reminders", reminders), ("monthly", monthly),
                            ("quotation queue", self.quotations), ("notice queue", self.notices)):
            with isolate(errors, name):
                stage(errors)
        if errors:
            raise CommandError("Portal processing errors: " + ", ".join(
                f"{stage}={count}" for stage, count in errors.items()
            ))

    def quotations(self, errors):
        cutoff = timezone.now() - timedelta(minutes=5)
        for pk in (
            QuoteEmailRequest.objects.filter(sent_at=None, cancelled_at=None, attempts__lt=5)
            .filter(Q(last_attempt_at=None) | Q(last_attempt_at__lte=cutoff))
            .values_list("pk", flat=True)
            .order_by("pk")[:200]
        ):
            with isolate(errors, "quotation", pk):
                send_quote(pk)

    def notices(self, errors):
        for pk in (
            NotificationDelivery.objects.filter(
                channel="email", status__in=["pending", "failed"], attempt_count__lt=5
            )
            .filter(Q(next_retry_at=None) | Q(next_retry_at__lte=timezone.now()))
            .values_list("pk", flat=True)
            .order_by("pk")[:200]
        ):
            with isolate(errors, "notice", pk):
                send_notice(pk)
