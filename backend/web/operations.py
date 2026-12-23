from decimal import Decimal

from django.core.exceptions import ValidationError as InvalidLine
from django.db import transaction
from django.db.models import Max, Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from customer.decisions import checked, sync_quotation_work
from customer.ledger import staff_region
from customer.sharing import audit, value
from . import models as m
from web.failure_alerts import report_failures
from .inspection_state import is_finalized_internal
from . import invoice_sources as sources
from .publication import publish


def next_number(region, kind):
    sequence, _ = m.DocumentNumberSequence.objects.get_or_create(
        region=region,
        document_type=kind,
        defaults={"prefix": f"{region.code}-{'INV' if kind=='invoice' else 'QT'}-"},
    )
    sequence = m.DocumentNumberSequence.objects.select_for_update().get(pk=sequence.pk)
    model = m.Invoice if kind == "invoice" else m.Quotation
    while True:
        number = f"{sequence.prefix}{sequence.next_number:06d}"
        sequence.next_number += 1
        if not model.objects.filter(region=region, number=number).exists():
            break
    sequence.save(update_fields=["next_number", "updated_at"])
    return number


def available_pending_charges(invoice):
    return m.PendingServiceCharge.objects.filter(
        job_equipment__job_id=invoice.job_id,
        job_equipment__status="completed",
        published_at__lte=timezone.now(),
        settled_offline_at__isnull=True,
    ).filter(Q(invoice_line__isnull=True) | Q(invoice_line__invoice__status="void"))


def selected_ids(data, field):
    selection = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2**63 - 1),
        allow_empty=False,
    )
    selection.bind(field_name=field, parent=None)
    return set(selection.run_validation(selection.get_value(data)))


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def add_pending_charges(request, pk):
    invoice = get_object_or_404(m.Invoice.objects.select_for_update(), pk=pk)
    for permission in ("change_invoice", "add_invoiceline", "change_pendingservicecharge"):
        staff_region(request.user, "web." + permission, invoice.region_id)
    if invoice.status != "draft":
        raise serializers.ValidationError("Add pending charges to a draft invoice.")
    ids = selected_ids(request.data, "charges")
    charges = list(m.PendingServiceCharge.objects.filter(
        pk__in=ids, job_equipment__job_id=invoice.job_id,
    ).select_for_update(of=("self",)).order_by("pk"))
    available = set(available_pending_charges(invoice).filter(pk__in=ids).values_list("pk", flat=True))
    if ids != available:
        raise serializers.ValidationError({"charges": "Select available pending charges for this job."})

    for charge in charges:
        charge.invoice_line = checked(m.InvoiceLine(
            invoice=invoice, job_equipment_id=charge.job_equipment_id,
            category="service", description=charge.description, quantity=Decimal("1"),
            unit_price=charge.amount, line_total=charge.amount, created_by=request.user,
        ))
        checked(charge)
    audit(request.user, "invoice.pending_charges_added", invoice, charges=sorted(ids))
    return Response({"id": invoice.pk}, status=201)


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def import_quotation_lines(request, pk):
    invoice = get_object_or_404(m.Invoice.objects.select_for_update(), pk=pk)
    for permission in ("change_invoice", "add_invoiceline"):
        staff_region(request.user, "web." + permission, invoice.region_id)
    if not sources.can_read_sources(request.user):
        from rest_framework.exceptions import PermissionDenied
        raise PermissionDenied()
    if invoice.status != "draft":
        raise serializers.ValidationError("Import quotation lines into a draft invoice.")
    ids = selected_ids(request.data, "lines")
    # Narrow by job before taking locks; recheck availability AFTER locking.
    candidate_ids = m.QuotationLine.objects.filter(
        pk__in=ids, quotation__job_equipment__job_id=invoice.job_id,
    ).values_list("pk", flat=True)
    sources.lock_sources(candidate_ids)
    chosen = list(sources.available_sources(invoice).filter(pk__in=ids))
    if ids != {line.pk for line in chosen}:
        raise serializers.ValidationError({"lines": "Select only available approved quotation lines for this invoice."})
    try:
        for quote in {line.quotation_id: line.quotation for line in chosen}.values():
            sources.allocate_quote(quote)
        position = invoice.lines.aggregate(last=Max("display_order"))["last"] or 0
        for offset, source in enumerate(chosen, start=1):
            checked(m.InvoiceLine(
                invoice=invoice, quotation_line=source,
                display_order=position + offset, created_by=request.user,
                **sources.source_values(source),
            ))
    except InvalidLine as exc:
        raise serializers.ValidationError(exc.messages) from exc
    audit(request.user, "invoice.quotation_lines_imported", invoice, lines=sorted(ids))
    return Response({"id": invoice.pk}, status=201)


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def remove_draft_invoice_content(request, pk, *, discard=False, quotation=False):
    invoice = get_object_or_404(m.Invoice.objects.select_for_update(), pk=pk)
    permission = "delete_invoice" if discard else "change_invoice"
    staff_region(request.user, "web." + permission, invoice.region_id)
    if invoice.status != "draft":
        raise serializers.ValidationError("Only draft invoices can be changed here.")
    if discard and not value(serializers.BooleanField(), request.data, "confirm"):
        raise serializers.ValidationError({"confirm": "Confirm that you want to discard this draft."})

    lines = invoice.lines.select_for_update(of=("self",))
    if not discard:
        ids = selected_ids(request.data, "lines")
        lines = lines.filter(pk__in=ids, **(
            {"quotation_line__isnull": False} if quotation else {"pendingservicecharge__isnull": False}
        ))
    line_ids = list(lines.order_by("pk").values_list("pk", flat=True))
    if not discard and ids != set(line_ids):
        raise serializers.ValidationError({"lines": "Select linked lines from this draft invoice."})
    if line_ids:
        staff_region(request.user, "web.delete_invoiceline", invoice.region_id)
    charges = m.PendingServiceCharge.objects.filter(invoice_line_id__in=line_ids)
    if charges.exists():
        staff_region(request.user, "web.change_pendingservicecharge", invoice.region_id)
        charges.update(invoice_line=None, updated_at=timezone.now())
    try:
        invoice.lines.filter(pk__in=line_ids).delete()
        audit(
            request.user, ("invoice.draft_discarded" if discard else
                           "invoice.quotation_lines_removed" if quotation else
                           "invoice.pending_charge_lines_removed"),
            invoice, lines=line_ids,
        )
        if discard:
            invoice.delete()
    except ProtectedError as exc:
        raise serializers.ValidationError("This draft or its lines are referenced by another record.") from exc
    return Response({"id": pk})


@api_view(["POST"])
@permission_classes([IsAdminUser])
@report_failures
@transaction.atomic
def issue(request, kind, pk):
    if kind not in ("invoice", "quotation"):
        raise serializers.ValidationError("Choose an invoice or quotation.")
    model = m.Invoice if kind == "invoice" else m.Quotation
    record = get_object_or_404(model.objects.select_for_update(), pk=pk)
    staff_region(request.user, "web.change_" + kind, record.region_id)
    if record.status != "draft":
        raise serializers.ValidationError("Only a draft can be issued.")
    company = record.company if kind == "invoice" else record.job_equipment.job.company
    lines = list(record.lines.select_for_update().order_by("pk"))
    if not lines:
        raise serializers.ValidationError("Add at least one line before issuing.")
    if kind == "invoice":
        sources.lock_sources({line.quotation_line_id for line in lines if line.quotation_line_id})
    for line in lines:
        try:
            line.full_clean()
        except InvalidLine as exc:
            raise serializers.ValidationError(exc.messages) from exc
    if kind == "invoice":
        charges = m.PendingServiceCharge.objects.filter(
            invoice_line__invoice=record,
        ).select_related(
            "invoice_line__invoice", "job_equipment",
        ).select_for_update(of=("self",)).order_by("pk")
        for charge in charges:
            try:
                charge.clean()
            except InvalidLine as exc:
                raise serializers.ValidationError(exc.messages) from exc
    record.subtotal = sum((line.line_total for line in lines), Decimal("0"))
    for field in ("discount", "tax_amount"):
        if field in request.data:
            amount = value(
                serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal("0")),
                request.data,
                field,
            )
            setattr(record, field, amount)
    if kind == "invoice" and any(line.quotation_line_id for line in lines):
        try:
            quote_discount, quote_tax, manual_subtotal = sources.source_amounts(lines)
        except InvalidLine as exc:
            raise serializers.ValidationError(exc.messages) from exc
        # On a mixed invoice these optional inputs apply ONLY to non-quoted
        # charges. Never let an override remove approved discount or tax.
        extra_discount = record.discount if "discount" in request.data else Decimal("0")
        extra_tax = record.tax_amount if "tax_amount" in request.data else Decimal("0")
        has_manual = any(not line.quotation_line_id for line in lines)
        if extra_discount > manual_subtotal:
            raise serializers.ValidationError({"discount": "Additional discount cannot exceed the non-quotation subtotal."})
        if not has_manual and (extra_discount or extra_tax):
            raise serializers.ValidationError("Discount and tax on imported quotation lines are fixed. No additional adjustment is allowed without non-quotation lines.")
        record.discount = quote_discount + extra_discount
        record.tax_amount = quote_tax + extra_tax
    record.total = record.subtotal - record.discount + record.tax_amount
    record.billing_snapshot = {
        "name": company.name,
        "address": company.billing_address,
        "tax_number": company.tax_number,
    }
    now = timezone.now()
    if kind == "quotation":
        record.expires_at = value(serializers.DateTimeField(), request.data, "expires_at")
        if record.expires_at <= now:
            raise serializers.ValidationError({"expires_at": "Choose a future expiry."})
        if record.previous_version_id:
            previous = m.Quotation.objects.select_for_update().get(pk=record.previous_version_id)
            if previous.status == "approved":
                raise serializers.ValidationError("An approved quotation cannot be replaced.")
            if previous.status == "sent":
                previous.status = "superseded"
                previous.save(update_fields=["status", "updated_at"])
            record.number = record.number or previous.number
        record.status, record.sent_at = "sent", now
    else:
        record.status, record.issued_at = "issued", now
    record.number = record.number or next_number(record.region, kind)
    checked(record)
    document = publish(request.user, kind, pk)
    if kind == "quotation":
        sync_quotation_work(record)
    audit(request.user, kind + ".issued", record, document=document.pk)
    return Response(
        {"id": record.pk, "number": record.number, "status": record.status, "document": document.pk}
    )


class PaymentForm(serializers.Serializer):
    idempotency_key = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal("0.01"))
    method = serializers.ChoiceField(choices=["cash", "bank_transfer", "qr", "other"])
    paid_at = serializers.DateTimeField()
    transaction_reference = serializers.CharField(
        max_length=150, required=False, allow_blank=True, default=""
    )
    corrects_id = serializers.IntegerField(min_value=1, required=False)


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def record_payment(request, pk):
    invoice = get_object_or_404(m.Invoice.objects.select_for_update(), pk=pk)
    staff_region(request.user, "web.add_payment", invoice.region_id)
    form = PaymentForm(data=request.data)
    form.is_valid(raise_exception=True)
    fields = form.validated_data
    old = m.Payment.objects.filter(idempotency_key=fields["idempotency_key"]).first()
    if old:
        if old.invoice_id != pk or any(getattr(old, key) != val for key, val in fields.items()):
            raise serializers.ValidationError("This payment reference has already been used.")
        return Response({"id": old.pk, "balance_due": str(invoice.balance_due)})
    if "corrects_id" in fields:
        get_object_or_404(invoice.payments, pk=fields["corrects_id"], status="void")
    row = checked(m.Payment(invoice=invoice, created_by=request.user, **fields))
    audit(request.user, "payment.posted", row, invoice=pk)
    return Response({"id": row.pk, "balance_due": str(invoice.balance_due)}, status=201)


def can_finalize_internal_report(user, report):
    return (
        report.purpose == m.InspectionReport.Purpose.INTERNAL
        and report.status == m.DocumentStatus.DRAFT
        and not is_finalized_internal(report)
        and report.technician.user_id == user.pk
    )


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def finalize_internal_report(request, pk):
    report = get_object_or_404(m.InspectionReport.objects.select_for_update(), pk=pk)
    staff_region(request.user, "web.change_inspectionreport", report.job_equipment.job.region_id)
    if not can_finalize_internal_report(request.user, report):
        raise serializers.ValidationError("Only the report's technician can finalize a draft internal reinspection.")
    report.finalized_at = timezone.now()
    checked(report)
    audit(request.user, "inspection.finalized", report, version=report.version)
    return Response({"id": report.pk, "status": "finalized"})


@api_view(["POST"])
@permission_classes([IsAdminUser])
@report_failures
@transaction.atomic
def submit_report(request, kind, pk):
    from customer.decisions import REPORTS, require_assigned_technician

    if kind not in REPORTS:
        raise serializers.ValidationError("Choose an inspection or completion card.")
    model, _ = REPORTS[kind]
    report = get_object_or_404(model.objects.select_for_update(), pk=pk)
    require_assigned_technician(request.user, report)
    if report.status != "draft" or getattr(report, "purpose", "customer") != "customer":
        raise serializers.ValidationError("Only a draft customer report can be submitted.")
    # Lock the accepted assignment through submission so a concurrent
    # reassignment cannot change its status between validation and publication.
    if not m.JobAssignment.objects.select_for_update().filter(
        pk=report.assignment_id, status=m.JobAssignment.Status.ACCEPTED,
    ).exists():
        raise serializers.ValidationError({
            "assignment": "Select a matching accepted assignment on the report and save it before submitting.",
        })
    report.status, report.submitted_at = "pending_approval", timezone.now()
    checked(report)
    publish(request.user, kind, report.pk)
    audit(request.user, kind + ".submitted", report, version=report.version)
    return Response({"id": report.pk, "status": report.status})


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def void_entry(request, kind, pk):
    reason = value(serializers.CharField(max_length=1000), request.data, "reason")
    if kind == "payment":
        payment = get_object_or_404(m.Payment, pk=pk)
        invoice = m.Invoice.objects.select_for_update().get(pk=payment.invoice_id)
        staff_region(request.user, "web.change_payment", invoice.region_id)
        record = m.Payment.objects.select_for_update().get(pk=pk)
        if record.status != "posted":
            raise serializers.ValidationError("This payment has already been voided.")
        record.voided_at, record.voided_by = timezone.now(), request.user
    elif kind == "invoice":
        record = get_object_or_404(m.Invoice.objects.select_for_update(), pk=pk)
        invoice = record
        staff_region(request.user, "web.change_invoice", invoice.region_id)
        if record.status != "issued" or record.amount_credited or record.amount_paid:
            raise serializers.ValidationError(
                "Only an issued invoice with no posted payments or credits can be voided."
            )
    else:
        raise serializers.ValidationError("Choose an invoice or payment.")
    record.status, record.void_reason = "void", reason
    checked(record)
    audit(request.user, kind + ".voided", record, reason=reason)
    return Response({"id": pk, "status": record.status, "balance_due": str(invoice.balance_due)})
