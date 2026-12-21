"""Changelist columns for records whose dropdown labels include extra context."""

from django.contrib import admin

from . import models as m


def column(heading, path, *, ordering=None, transform=None):
    names = path.split("__")

    def value(row):
        for name in names:
            if row is None:
                return None
            row = getattr(row, name)
        return transform(row) if transform and row is not None else row

    value.__name__ = heading.lower().replace(" ", "_")
    return admin.display(description=heading, ordering=ordering or path)(value)


def identifier(heading):
    return column(heading, "pk", transform=lambda pk: f"#{pk}")


def machine_context(path):
    return (
        column("Job equipment", f"{path}__reference", ordering=f"{path}__job_id"),
        column("Company", f"{path}__job__company__name"),
        column("Job site", f"{path}__job__site__name"),
        column("Equipment", f"{path}__equipment", ordering=f"{path}__equipment__serial_number"),
    )


def job_type(path):
    return column("Job type", f"{path}__get_job_type_display",
                  ordering=f"{path}__job_type", transform=lambda display: display())


def amc_reference(path):
    return column(
        "AMC reference", path, ordering=f"{path}__contract__contract_number",
        transform=lambda coverage: f"{coverage.contract.contract_number} · {coverage.internal_reference}",
    )


def format_money(value):
    return f"{value:,.2f}"


def format_quantity(value):
    # Strip only fractional trailing zeroes; retain all meaningful precision.
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def invoice_line_amount(heading, field):
    def amount(row):
        return f"{format_money(getattr(row, field))} {row.invoice.currency}"

    amount.__name__ = field
    return admin.display(description=heading, ordering=field)(amount)


@admin.display(description="Original AMC due date", ordering="original_due_date")
def original_amc_due_date(row):
    if row.purpose == m.ServiceAppointment.Purpose.MAINTENANCE and row.job_equipment.amc_coverage_id:
        return row.original_due_date
    return None


def invoice_reference(path):
    return column("Invoice", path, ordering=f"{path}__number", transform=str)


def report_reference(report):
    return f"{report.job_equipment.reference} · v{report.version}"


def document_subject(document):
    for field in (
        "inspection_report", "completion_card", "quotation", "internal_purchase_report",
    ):
        if getattr(document, f"{field}_id", None):
            return getattr(document, field)
    return getattr(document, "invoice", None)


@admin.display(description="Source")
def source_reference(row):
    subject = document_subject(row)
    if isinstance(subject, (m.InspectionReport, m.JobCompletionCard)):
        return report_reference(subject)
    return str(subject) if subject else None


@admin.display(description="Company")
def source_company(row):
    subject = document_subject(row)
    if isinstance(subject, m.Invoice):
        return subject.job.company.name
    if subject:
        return subject.job_equipment.job.company.name
    return None


@admin.display(description="Quotation", ordering="number")
def quotation_number(row):
    return row.number or f"Draft #{row.pk}"


@admin.display(description="Invoice", ordering="number")
def invoice_number(row):
    return row.number or f"Draft #{row.pk}"


@admin.display(description="Company")
def returned_document_company(row):
    return source_company(row.source_document)


invoice_company = column("Company", "invoice__job__company__name")
invoice_site = column("Job site", "invoice__job__site__name")
invoice_job = column("Job", "invoice__job_id", transform=lambda pk: f"Job {pk}")


LIST_COLUMNS = {
    m.ServiceJob: (column("Job", "pk", transform=lambda pk: f"Job {pk}"),),
    m.RentalOrder: (column("Order", "pk", transform=lambda pk: f"RNT-{pk}"),),
    m.JobAssignment: (
        identifier("Assignment"), *machine_context("job_equipment"),
        job_type("job_equipment__job"), amc_reference("job_equipment__amc_coverage"),
        column("Requested date", "job_equipment__job__requested_date"),
    ),
    m.RescheduleRequest: (
        identifier("Request"), *machine_context("appointment__job_equipment"),
        column("Purpose", "appointment__get_purpose_display", ordering="appointment__purpose",
               transform=lambda display: display()),
        "original_start", "proposed_date", "status",
    ),
    m.ServiceUpdate: (
        identifier("Update"), "status", *machine_context("job_equipment"),
        column("Update time", "event_at"),
    ),
    m.ServiceAppointment: (
        identifier("Appointment"), "purpose", "status",
        *machine_context("job_equipment"), job_type("job_equipment__job"),
        amc_reference("job_equipment__amc_coverage"), original_amc_due_date,
        "scheduled_start", "scheduled_end",
    ),
    m.ServiceAttachment: (
        identifier("Attachment"), "category", "caption",
        *machine_context("job_equipment"), "created_at",
    ),
    m.InspectionFinding: (
        identifier("Finding"),
        column("Inspection", "report", ordering="report__version", transform=report_reference),
        "component", "condition", *machine_context("report__job_equipment")[1:],
    ),
    m.JobCompletionCard: (
        column("Completion card", "job_equipment", ordering="job_equipment__job_id",
               transform=lambda row: row.reference),
        "version", "status", *machine_context("job_equipment")[1:],
    ),
    m.CompletionWorkItem: (
        identifier("Work item"),
        column("Completion card", "card", ordering="card__version", transform=report_reference),
        "component", "quantity_used", *machine_context("card__job_equipment")[1:],
    ),
    m.Quotation: (
        quotation_number,
        "version", "status", *machine_context("job_equipment"), "total", "currency",
    ),
    m.QuotationLine: (
        identifier("Line"), column("Quotation", "quotation", ordering="quotation__number"),
        "description", "quantity", "line_total", "display_order", *machine_context("quotation__job_equipment")[:2],
    ),
    m.Invoice: (
        invoice_number,
        "status", "payment_status", "company", column("Job", "job_id", transform=lambda pk: f"Job {pk}"),
        column("Job site", "job__site__name"),
        column("Total", "total", transform=format_money), "paid_amount", "credited_amount",
        "pending_amount", "currency", "due_date_display",
    ),
    m.InvoiceLine: (
        identifier("Line"), invoice_reference("invoice"), invoice_company,
        "description", column("Quantity", "quantity", transform=format_quantity),
        invoice_line_amount("Unit price", "unit_price"), invoice_line_amount("Line total", "line_total"),
        "display_order",
    ),
    m.Payment: (
        identifier("Payment"), invoice_reference("invoice"), invoice_company,
        "transaction_reference", "amount", column("Currency", "invoice__currency"),
        "status", "paid_at",
    ),
    m.CreditNote: (
        "number", invoice_reference("invoice"), invoice_company, invoice_job, invoice_site,
    ),
    m.PendingServiceCharge: (
        identifier("Charge"), "description", *machine_context("job_equipment"),
        "amount", "published_at",
    ),
    m.InternalPurchaseReport: (
        column("Purchase report", "pk", transform=lambda pk: f"Report #{pk}"),
        "version", "status", *machine_context("job_equipment"),
    ),
    m.InternalPurchaseReportLine: (
        "part_name", column("Purchase report", "report", ordering="report__version",
                            transform=report_reference),
        "part_number", "quantity", "designation", *machine_context("report__job_equipment")[1:],
    ),
    m.GeneratedDocument: (
        column("Document", "document_number"),
        column("Document type", "template__get_document_type_display", ordering="template__document_type",
               transform=lambda display: display()),
        source_reference, source_company, "status", "generated_at",
    ),
    m.DocumentApproval: (
        identifier("Approval"), source_reference, source_company,
        "signer_role", "decision", "approved_at",
    ),
    m.EmailApprovalSubmission: (
        identifier("Return"), column("Document", "source_document__document_number"),
        returned_document_company,
        "status", "received_at",
    ),
    m.QuoteEmailRequest: (
        identifier("Email request"), column("Document", "document__document_number"),
        column("Company", "document__quotation__job_equipment__job__company__name"),
        "recipient", "sent_at", "cancelled_at",
    ),
}
