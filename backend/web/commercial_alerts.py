"""Staff-only reminders. Recheck current eligibility on every scheduled pass."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from . import models as m
from .staff_events import regional, send


def invoice_candidates(region, now):
    machines = m.JobEquipment.objects.filter(job_id=OuterRef("pk"))
    charges = m.PendingServiceCharge.objects.filter(job_equipment__job_id=OuterRef("pk"))
    outstanding = charges.filter(
        published_at__lte=now, settled_offline_at=None, job_equipment__status="completed",
    ).filter(Q(invoice_line=None) | Q(invoice_line__invoice__status="void"))
    # A job can have multiple machines. Never propose a second invoice for an
    # existing draft, or bill an AMC visit solely because its card was approved.
    return m.ServiceJob.objects.filter(
        region=region, company__region=region, company__is_active=True,
        status="completed", is_historical_import=False,
    ).filter(
        Exists(machines.filter(status="completed")),
        ~Exists(machines.exclude(status__in=("completed", "cancelled"))),
        ~Exists(m.Invoice.objects.filter(job_id=OuterRef("pk"), status__in=("draft", "issued"))),
    ).filter(
        Exists(outstanding) | (~Q(job_type="amc") & ~Exists(charges))
    ).select_related("company")


def commercial(cmd):
    region, now = cmd.region, cmd.now
    tz = ZoneInfo(region.timezone)
    quotes = m.Quotation.objects.filter(
        region=region, job_equipment__job__region=region,
        job_equipment__job__is_historical_import=False,
        job_equipment__job__company__is_active=True,
        status__in=("sent", "expired"), sent_at__lte=now,
        expires_at__gt=now - timedelta(hours=cmd.cfg["expiry_catchup_hours"]),
        expires_at__lte=now + timedelta(hours=cmd.cfg["quotation_hours"]),
    ).exclude(job_equipment__job__status__in=("completed", "closed", "cancelled")).exclude(
        job_equipment__status__in=("completed", "cancelled"),
    ).exclude(next_version__status__in=("sent", "approved", "rejected", "expired", "superseded"))
    for q in quotes.select_related("job_equipment__job__company"):
        key = f"quote:{q.pk}:{q.expires_at.isoformat()}"
        stamp = timezone.localtime(q.expires_at, tz).strftime("%d %b %Y %H:%M")
        description = f"{q.job_equipment.job.company.name} · Service {q.job_equipment.reference}"
        if q.expires_at <= now:
            cmd.emit(q, "quotation_expired", f"expired:{key}", f"Quotation expired · {q}",
                     f"{description}\nExpired {stamp} ({tz.key}). Review whether a revision is needed.")
        elif q.status == "sent":
            cmd.emit(q, "quotation_reminder", f"waiting:{key}", f"Awaiting customer response · {q}",
                     f"{description}\nExpires {stamp} ({tz.key}). Follow up with the customer.",
                     regional(region.pk, ("Manager", "Sales Executive")), "followup")

    invoices = m.Invoice.objects.filter(
        region=region, company__region=region, company__is_active=True, job__region=region,
        job__is_historical_import=False, status="issued", due_date__lt=cmd.today,
    ).select_related("company")
    for invoice in invoices:
        amount = invoice.balance_due
        if amount > 0:
            cmd.emit(invoice, "payment_overdue", f"invoice:{invoice.pk}:{invoice.due_date}",
                     f"Overdue invoice · {invoice.number}",
                     f"{invoice.company.name} · Due {invoice.due_date}\n"
                     f"Outstanding at notification: {invoice.currency} {amount:,.2f}")

    for job in invoice_candidates(region, now):
        cmd.emit(job, "invoice_needed", f"billing:{job.pk}", f"Review billing · Job {job.pk}",
                 f"{job.company.name} · Work completed without a draft or issued invoice. "
                 "Check billable work before creating an invoice.")

    for machine in cmd.machines().filter(estimated_completion__lt=now).select_related("job__company"):
        eta = machine.estimated_completion
        cmd.emit(machine, "completion_late", f"eta:{machine.pk}:{eta.isoformat()}",
                 f"Estimated completion passed · {machine.reference}",
                 f"{machine.job.company.name} · {machine.get_status_display()}\n"
                 f"Estimate: {timezone.localtime(eta, tz):%d %b %Y %H:%M} ({tz.key}). Review progress.")


def failure(target, region_id, event, key, title, body, preview=False):
    if not region_id:
        return 0
    return send(None, target, regional(region_id, ("Admin",)), event,
                f"team:{region_id}:admin:failure:{key}", title, body, preview=preview)


def email_failure(row, preview=False):
    if isinstance(row, m.QuoteEmailRequest):
        if row.sent_at or row.cancelled_at or row.attempts < 5:
            return 0
        target = row.document.quotation
        if not target:
            return 0
        region_id, key, label = target.region_id, "quote", f"Quotation {target}"
    else:
        if row.channel != "email" or row.status != "failed" or row.attempt_count < 5 or row.sent_at:
            return 0
        note = row.notification
        target = getattr(note.recipient, "customer_company", None)
        if not target or note.event_key.startswith("staff:"):
            return 0
        region_id, key, label = target.region_id, "notice", note.get_event_type_display()
    return failure(target, region_id, "email_failed", f"{key}:{row.pk}",
                   f"Email delivery failed · {label}",
                   f"Retry limit reached for {key} #{row.pk}. Check the recipient and mail service.",
                   preview)


def failures(cmd):
    region = cmd.region
    notices = m.NotificationDelivery.objects.filter(
        channel="email", status="failed", attempt_count__gte=5, sent_at=None,
        notification__recipient__customer_company__region=region,
    ).select_related("notification__recipient__customer_company")
    quotes = m.QuoteEmailRequest.objects.filter(
        document__quotation__region=region, attempts__gte=5, sent_at=None, cancelled_at=None,
    ).select_related("document__quotation")
    for rows in (notices, quotes):
        for row in rows:
            cmd.counts["email_failed"] += email_failure(row, cmd.preview)
    from .portal_admin import REGION_PATHS
    matches = Q()
    for path in REGION_PATHS[m.GeneratedDocument]:
        matches |= Q(**{path: region})
    for doc in m.GeneratedDocument.objects.filter(matches, status="failed"):
        cmd.counts["document_failed"] += failure(
            doc, region.pk, "document_failed", f"stored:{doc.pk}",
            f"Document generation failed · {doc.document_number}",
            "Review the failed document and its source before retrying.", cmd.preview,
        )
