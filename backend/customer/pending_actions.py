from zoneinfo import ZoneInfo

from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from web.work_lifecycle import TERMINAL_JOBS, TERMINAL_MACHINES
from web.models import (
    EmailApprovalSubmission, InspectionReport, Invoice, JobCompletionCard, Quotation,
    RescheduleRequest,
)


def current_versions(rows):
    newer = rows.filter(job_equipment_id=OuterRef("job_equipment_id"), version__gt=OuterRef("version"))
    return rows.filter(~Exists(newer.exclude(status="draft")))


def issued_balances(company):
    from .ledger import invoice_ledger

    invoices = Invoice.objects.filter(company=company, status="issued").select_related(
        "region", "job"
    ).prefetch_related("payments", "credit_notes")
    for invoice in invoices:
        yield invoice, invoice_ledger(invoice, summary_only=True)


def customer_actions(company, *, issued=None):
    """Index open work independently of notification delivery and read state."""
    scope = {"job_equipment__job__company": company}
    actions = {}

    def add(kind, row, reference, instruction):
        actions[(kind, row.pk)] = {
            "kind": kind, "id": row.pk, "reference": reference, "instruction": instruction,
        }

    quotes = current_versions(Quotation.objects.filter(**scope))
    for q in quotes.filter(status="sent", expires_at__gt=timezone.now()):
        add("quotation", q, q.number, "Review quotation")

    for i, summary in (issued_balances(company) if issued is None else issued):
        if summary["is_overdue"]:
            add("invoice", i, i.number, "Review overdue balance")

    for model, field, label in (
        (InspectionReport, "inspection_report", "inspection report"),
        (JobCompletionCard, "completion_card", "completion card"),
    ):
        rows = model.objects.filter(**scope)
        if model == InspectionReport:
            rows = rows.filter(purpose="customer")
        awaiting_staff = EmailApprovalSubmission.objects.filter(
            status="pending", **{f"source_document__{field}": OuterRef("pk")}
        )
        rows = current_versions(rows).filter(~Exists(awaiting_staff), status="pending_approval")
        for report in rows.select_related("job_equipment__job"):
            add(model._meta.model_name, report, report.job_equipment.reference,
                f"Sign {label} on site or return the signed PDF by email")

    proposals = RescheduleRequest.objects.filter(
        appointment__job_equipment__job__company=company, status="alternative",
        alternative_accepted_at=None, alternative_date__isnull=False,
        appointment_version=F("appointment__schedule_version"),
        appointment__status__in=["planned", "confirmed"], appointment__actual_arrival=None,
        appointment__actual_end=None, appointment__job_equipment__completed_at=None,
    ).exclude(appointment__job_equipment__job__status__in=TERMINAL_JOBS).exclude(
        appointment__job_equipment__status__in=TERMINAL_MACHINES,
    ).select_related("appointment__job_equipment__job__region")
    for proposal in proposals:
        machine = proposal.appointment.job_equipment
        if proposal.alternative_date > timezone.localdate(timezone=ZoneInfo(machine.job.region.timezone)):
            add("reschedule", proposal, machine.reference, "Respond to proposed visit date")
            actions[("reschedule", proposal.pk)]["event_key"] = (
                f"reschedule:{proposal.pk}:alternative:{proposal.alternative_date}:{proposal.appointment_version}"
            )
    return actions


def notice_action_key(note):
    if note.event_type in ("quotation_sent", "quotation_reminder"):
        return "quotation", note.quotation_id
    if note.event_type == "payment_overdue":
        return "invoice", note.invoice_id
    if note.event_type == "report_approval" and note.document_id:
        document = note.document
        if document.inspection_report_id:
            return "inspectionreport", document.inspection_report_id
        return "jobcompletioncard", document.completion_card_id
    if note.event_type == "reschedule_decision":
        parts = note.event_key.split(":")
        if len(parts) == 5 and parts[0] == "reschedule" and parts[1].isdigit():
            return "reschedule", int(parts[1])
    return None
