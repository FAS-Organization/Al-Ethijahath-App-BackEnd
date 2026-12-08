"""Record descriptions for staff screens and the joins needed to render them."""

from operator import attrgetter

from . import models as m
from .record_labels import RECORD_LABELS


def job_place(job):
    return f"{job.company.name} · {job.site.name}"


def machine_description(machine):
    return f"{job_place(machine.job)} · {machine.equipment}"


def machine_label(path, model, label=None):
    machine = attrgetter(path) if path else lambda row: row
    prefix = path.replace(".", "__") + "__" if path else ""
    joins = tuple(prefix + part for part in (
        "job__company", "job__site", "equipment__equipment_type",
    ))
    existing, describe = RECORD_LABELS.get(model, ((), str))
    describe = label or describe

    def render(row):
        return f"{describe(row)} · {machine_description(machine(row))}"

    if model is m.JobAssignment:
        joins += ("technician__user",)
    return (*existing, *joins), render


def assignment_label(row):
    return f"{row} · {row.get_status_display()} · #{row.pk}"


def invoice_label(row):
    return f"{row} · Job {row.job_id} · {job_place(row.job)}"


def document_source(row):
    for field in ("inspection_report", "completion_card", "quotation", "internal_purchase_report"):
        if getattr(row, field + "_id"):
            source = getattr(row, field)
            return f"{source.job_equipment.reference} v{source.version} · {job_place(source.job_equipment.job)}"
    if row.invoice_id:
        return invoice_label(row.invoice)
    return f"Document #{row.pk}"


def approval_context(row):
    source = row.inspection_report or row.completion_card or row.quotation
    return job_place(source.job_equipment.job) if source else f"Approval #{row.pk}"


def document_joins():
    paths = ["invoice__job__company", "invoice__job__site"]
    for source in ("inspection_report", "completion_card", "quotation", "internal_purchase_report"):
        paths.extend(f"{source}__job_equipment__job__{field}" for field in ("company", "site"))
    return tuple(paths)


def with_detail(model, joins, detail):
    existing, describe = RECORD_LABELS.get(model, ((), str))
    return (*existing, *joins), lambda row: f"{describe(row)} · {detail(row)}"


ADMIN_LABELS = {
    **RECORD_LABELS,
    m.ServiceJob: (("company", "site"), lambda r: f"Job {r.pk} · {job_place(r)}"),
    m.JobEquipment: machine_label("", m.JobEquipment),
    m.JobAssignment: machine_label("job_equipment", m.JobAssignment, assignment_label),
    m.ServiceAppointment: machine_label("job_equipment", m.ServiceAppointment),
    m.RescheduleRequest: machine_label("appointment.job_equipment", m.RescheduleRequest),
    m.ServiceUpdate: machine_label("job_equipment", m.ServiceUpdate),
    m.ServiceAttachment: machine_label("job_equipment", m.ServiceAttachment),
    m.InspectionReport: machine_label("job_equipment", m.InspectionReport),
    m.InspectionFinding: machine_label("report.job_equipment", m.InspectionFinding),
    m.JobCompletionCard: machine_label("job_equipment", m.JobCompletionCard),
    m.CompletionWorkItem: machine_label("card.job_equipment", m.CompletionWorkItem),
    m.InternalPurchaseReport: machine_label("job_equipment", m.InternalPurchaseReport),
    m.InternalPurchaseReportLine: machine_label(
        "report.job_equipment", m.InternalPurchaseReportLine,
        lambda r: f"{r.report} · {r.part_name} · Purchase line #{r.pk}",
    ),
    m.Quotation: machine_label("job_equipment", m.Quotation, lambda r: f"{r} · {r.job_equipment.reference}"),
    m.QuotationLine: machine_label(
        "quotation.job_equipment", m.QuotationLine,
        lambda r: f"{r.quotation} · {r.quotation.job_equipment.reference} · {r.description[:70]} · Line #{r.pk}",
    ),
    m.PendingServiceCharge: machine_label("job_equipment", m.PendingServiceCharge),
    m.Invoice: (("job__site", "job__company"), invoice_label),
    m.InvoiceLine: (("invoice__job__site", "invoice__job__company"), lambda r: (
        f"{invoice_label(r.invoice)} · {r.description[:70]} · Line #{r.pk}"
    )),
    m.Payment: with_detail(m.Payment, ("invoice__job__site", "invoice__job__company"),
                           lambda r: job_place(r.invoice.job)),
    m.CreditNote: (("invoice__job__company", "invoice__job__site"),
                   lambda r: f"{r.number} · {invoice_label(r.invoice)}"),
    m.CustomerApprover: with_detail(m.CustomerApprover, ("company",), lambda r: r.company.name),
    m.AMCContract: with_detail(m.AMCContract, ("company",), lambda r: r.company.name),
    m.AMCEquipmentCoverage: with_detail(
        m.AMCEquipmentCoverage, ("contract__company", "equipment__equipment_type"),
        lambda r: f"{r.contract.company.name} · {r.equipment}",
    ),
    m.AMCMonthlySummary: with_detail(m.AMCMonthlySummary, ("contract__company",), lambda r: r.contract.company.name),
    m.DocumentApproval: with_detail(
        m.DocumentApproval,
        tuple(f"{source}__job_equipment__job__{field}"
              for source in ("inspection_report", "completion_card", "quotation")
              for field in ("company", "site")),
        approval_context,
    ),
    m.GeneratedDocument: with_detail(m.GeneratedDocument, document_joins(), document_source),
    m.EmailApprovalSubmission: with_detail(
        m.EmailApprovalSubmission, tuple("source_document__" + path for path in document_joins()),
        lambda r: document_source(r.source_document),
    ),
    m.QuoteEmailRequest: with_detail(
        m.QuoteEmailRequest, ("document__quotation__job_equipment__job__company",),
        lambda r: r.document.quotation.job_equipment.job.company.name if r.document.quotation_id else r.recipient,
    ),
    m.RentalOrder: with_detail(m.RentalOrder, ("company",), lambda r: r.company.name),
    m.RentalOrderLine: with_detail(m.RentalOrderLine, ("order__company",), lambda r: r.order.company.name),
    m.Notification: with_detail(m.Notification, ("recipient",), lambda r: r.recipient.email),
    m.NotificationDelivery: with_detail(
        m.NotificationDelivery, ("notification__recipient",), lambda r: r.notification.recipient.email,
    ),
    m.ReminderOccurrence: with_detail(m.ReminderOccurrence, ("policy__region",), lambda r: r.policy.region.name),
}


def staff_label(row):
    entry = ADMIN_LABELS.get(type(row))
    return entry[1](row) if entry else str(row)
