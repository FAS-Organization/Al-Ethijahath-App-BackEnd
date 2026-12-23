"""Approved quotation billing: full source lines, not free-text matching."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef

from . import models as m


SOURCE_FIELDS = ("job_equipment_id", "category", "description", "quantity", "unit_price", "line_total")
ZERO = Decimal("0.00")


def can_read_sources(user):
    return all(
        user.has_perm(f"web.view_{name}") or user.has_perm(f"web.change_{name}")
        for name in ("quotation", "quotationline")
    )


def unbilled_sources(rows, *, current_line_id=None):
    existing = m.InvoiceLine.objects.filter(
        quotation_line_id=OuterRef("pk"),
    ).exclude(invoice__status="void").exclude(pk=current_line_id)
    newer = m.Quotation.objects.filter(
        job_equipment_id=OuterRef("quotation__job_equipment_id"),
        version__gt=OuterRef("quotation__version"),
    )
    return rows.filter(quotation__status="approved").filter(~Exists(existing), ~Exists(newer))


def available_sources(invoice):
    return unbilled_sources(m.QuotationLine.objects.filter(
        quotation__job_equipment__job_id=invoice.job_id,
        quotation__region_id=invoice.region_id, quotation__currency=invoice.currency,
        quotation__job_equipment__job__company_id=invoice.company_id,
    )).select_related("quotation__job_equipment__equipment").order_by(
        "quotation__job_equipment__suffix", "quotation_id", "display_order", "pk",
    )


def source_values(source):
    return dict(
        job_equipment_id=source.quotation.job_equipment_id,
        category="other" if source.category == "misc" else source.category,
        description=source.description, quantity=source.quantity,
        unit_price=source.unit_price, line_total=source.line_total,
    )


def validate_source(line):
    source = line.quotation_line
    quote = source.quotation
    invoice = line.invoice
    if (quote.job_equipment.job_id != invoice.job_id
            or quote.region_id != invoice.region_id or quote.currency != invoice.currency
            or quote.job_equipment.job.company_id != invoice.company_id):
        raise ValidationError("Quotation line must belong to the same invoice job, customer, region and currency.")
    if not unbilled_sources(m.QuotationLine.objects.filter(pk=source.pk),
                           current_line_id=line.pk).exists():
        raise ValidationError("This quotation line is not available: it is already on an active invoice or is not a current approved quotation.")
    if any(getattr(line, name) != value for name, value in source_values(source).items()):
        raise ValidationError("A linked invoice line must match the approved quotation exactly. Remove and re-import the draft line if necessary.")


def lock_sources(ids):
    # All application writes reserving source lines acquire the invoice lock
    # first, then the same source rows in PK order, even across different invoices.
    return list(m.QuotationLine.objects.select_for_update().filter(
        pk__in=ids,
    ).order_by("pk"))


def allocate_quote(quote):
    """Allocate document-level discount/tax in whole cents over ALL source lines.

    Cumulative rounding (half up) makes the allocations stable across invoice
    grouping/order and guarantees the final cent reconciles. A zero subtotal
    has no discount; if it has tax, allocate that tax to its first line.
    """
    lines = list(quote.lines.order_by("display_order", "pk"))
    if not lines or sum((row.line_total for row in lines), ZERO) != quote.subtotal:
        raise ValidationError("Approved quotation subtotal does not match its lines. Review the source quotation before invoicing.")
    def cents(amount):
        return int(amount * 100)

    subtotal = cents(quote.subtotal)
    discount, tax = cents(quote.discount), cents(quote.tax_amount)
    running = prev_discount = prev_tax = 0
    result = {}
    for row in lines:
        if row.line_total != m.calculate_line_total(row.quantity, row.unit_price):
            raise ValidationError("An approved quotation line has an inconsistent amount.")
        running += cents(row.line_total)
        def apportioned(amount):
            if not subtotal:
                return amount
            return (2 * running * amount + subtotal) // (2 * subtotal)
        next_discount, next_tax = apportioned(discount), apportioned(tax)
        result[row.pk] = (
            Decimal(next_discount - prev_discount) / 100,
            Decimal(next_tax - prev_tax) / 100,
        )
        prev_discount, prev_tax = next_discount, next_tax
    return result


def source_amounts(lines):
    allocations = {}
    discount = tax = manual_subtotal = ZERO
    for line in lines:
        if not line.quotation_line_id:
            manual_subtotal += line.line_total
            continue
        source = line.quotation_line
        if source.quotation_id not in allocations:
            allocations[source.quotation_id] = allocate_quote(source.quotation)
        d, t = allocations[source.quotation_id][source.pk]
        discount += d
        tax += t
    return discount, tax, manual_subtotal


def source_label(line):
    quote = line.quotation
    machine = quote.job_equipment
    return (f"{machine.reference} · {machine.equipment} · {quote} · Line #{line.pk} · "
            f"{line.description} · {line.quantity} × {quote.currency} {line.unit_price:,.2f} "
            f"= {quote.currency} {line.line_total:,.2f}")
