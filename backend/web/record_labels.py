"""Readable names for records and the relations needed to display them."""

from zoneinfo import ZoneInfo

from django.utils import timezone

from . import models as m
from .inspection_state import inspection_status_label


def _appointment_label(row):
    visit_time = row.actual_arrival or row.scheduled_start
    local_day = timezone.localdate(
        visit_time, ZoneInfo(row.job_equipment.job.region.timezone)
    )
    return f"{row.job_equipment.reference} · {row.get_purpose_display()} · {local_day:%d %b %Y}"


def _approval_label(row):
    if row.inspection_report_id:
        source = row.inspection_report
        reference = f"Inspection {source.job_equipment.reference} v{source.version}"
    elif row.completion_card_id:
        source = row.completion_card
        reference = f"Completion card {source.job_equipment.reference} v{source.version}"
    elif row.quotation_id:
        reference = str(row.quotation)
    else:
        reference = f"Approval #{row.pk}"
    return f"{reference} · {row.get_signer_role_display()} · {row.get_decision_display()}"


def _invoice_label(invoice):
    return f"{invoice} · Job {invoice.job_id} · {invoice.job.site.name}"


# The related fields are loaded with the rows used to render each label.
RECORD_LABELS = {
    m.Invoice: (("job__site",), _invoice_label),
    m.Equipment: (("equipment_type", "company"), lambda r: (
        f"{r} · {r.company.name}"
    )),
    m.DocumentTemplate: ((), lambda r: (
        f"{r.get_document_type_display()} · v{r.version} · "
        f"{'Active' if r.is_active else 'Inactive'}"
    )),
    m.DocumentNumberSequence: (("region",), lambda r: (
        f"{r.region.name} · {r.get_document_type_display()} · {r.prefix}"
    )),
    m.AMCContract: ((), lambda r: (
        f"{r.contract_number} · {r.start_date:%d %b %Y} to {r.end_date:%d %b %Y}"
    )),
    m.AMCEquipmentCoverage: (("contract",), lambda r: (
        f"{r.contract.contract_number} · {r.internal_reference} · "
        f"{r.start_date:%d %b %Y} to {r.end_date:%d %b %Y}"
    )),
    m.AMCMonthlySummary: (("contract",), lambda r: (
        f"{r.contract.contract_number} · {r.month_start:%b %Y}"
    )),
    m.ServiceAppointment: (("job_equipment__job__region",), _appointment_label),
    m.RescheduleRequest: (("appointment__job_equipment",), lambda r: (
        f"{r.appointment.job_equipment.reference} · {r.proposed_date:%d %b %Y} · "
        f"{r.get_status_display()}"
    )),
    m.ServiceUpdate: (("job_equipment",), lambda r: (
        f"{r.job_equipment.reference} · {r.get_status_display()} · Update #{r.pk}"
    )),
    m.ServiceAttachment: (("job_equipment",), lambda r: (
        f"{r.job_equipment.reference} · {r.caption or r.category} · Attachment #{r.pk}"
    )),
    m.InspectionReport: (("job_equipment",), lambda r: (
        f"{r.job_equipment.reference} · {r.get_purpose_display()} · "
        f"v{r.version} · {inspection_status_label(r)}"
    )),
    m.InspectionFinding: (("report__job_equipment",), lambda r: (
        f"{r.report.job_equipment.reference} v{r.report.version} · {r.component} · Finding #{r.pk}"
    )),
    m.JobCompletionCard: (("job_equipment",), lambda r: (
        f"{r.job_equipment.reference} · Completion card v{r.version} · {r.get_status_display()}"
    )),
    m.CompletionWorkItem: (("card__job_equipment",), lambda r: (
        f"{r.card.job_equipment.reference} v{r.card.version} · {r.component} · Work item #{r.pk}"
    )),
    m.DocumentApproval: ((
        "inspection_report__job_equipment", "completion_card__job_equipment", "quotation",
    ), _approval_label),
    m.GeneratedDocument: (("template",), lambda r: (
        f"{r.document_number} · {r.template.get_document_type_display()} · {r.get_status_display()}"
    )),
    m.EmailApprovalSubmission: (("source_document",), lambda r: (
        f"{r.source_document.document_number} · {r.get_status_display()} · Return #{r.pk}"
    )),
    m.InternalPurchaseReportLine: (("report__job_equipment",), lambda r: (
        f"{r.report.job_equipment.reference} · {r.part_name} · Purchase line #{r.pk}"
    )),
    m.QuotationLine: (("quotation",), lambda r: (
        f"{r.quotation} · {r.description[:70]} · Line #{r.pk}"
    )),
    m.InvoiceLine: (("invoice__job__site",), lambda r: (
        f"{_invoice_label(r.invoice)} · {r.description[:70]} · Line #{r.pk}"
    )),
    m.QuoteEmailRequest: (("document",), lambda r: (
        f"{r.document.document_number} · Email request #{r.pk}"
    )),
    m.Payment: (("invoice",), lambda r: (
        f"{r.invoice} · {r.invoice.currency} {r.amount:.2f} · "
        f"{r.transaction_reference or f'Payment #{r.pk}'}"
    )),
    m.PendingServiceCharge: (("job_equipment",), lambda r: (
        f"{r.job_equipment.reference} · {r.description[:70]} · Charge #{r.pk}"
    )),
    m.RentalOrder: ((), lambda r: f"RNT-{r.pk} · {r.get_status_display()}"),
    m.RentalOrderLine: ((), lambda r: (
        f"RNT-{r.order_id} · {r.name_snapshot} × {r.quantity}"
    )),
    m.Notification: ((), lambda r: f"{r.title} · Notification #{r.pk}"),
    m.NotificationDelivery: (("notification",), lambda r: (
        f"{r.notification.title} · {r.get_channel_display()} · {r.get_status_display()}"
    )),
    m.ReminderPolicy: (("region",), lambda r: (
        f"{r.region.name} · {r.get_reminder_type_display()} · "
        f"{'Enabled' if r.is_enabled else 'Disabled'}"
    )),
    m.ReminderOccurrence: (("policy",), lambda r: (
        f"{r.policy.get_reminder_type_display()} · "
        f"{timezone.localdate(r.scheduled_at):%d %b %Y} · {r.get_status_display()} · #{r.pk}"
    )),
    m.AuditEvent: ((), str),
}
