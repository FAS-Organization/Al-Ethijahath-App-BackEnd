"""Regional invoice controls shared by the worker, posting forms and statements."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import OuterRef, Subquery
from web import models as w

from .models import CreditTaxReview
from .reporting import regions_for


def reviewed_credits():
    latest = CreditTaxReview.objects.filter(credit_id=OuterRef("pk")).order_by("-pk")
    return w.CreditNote.objects.annotate(review_id=Subquery(latest.values("pk")[:1]), verified_tax=Subquery(latest.values("tax")[:1]))


def credit_balance(invoice):
    # Until reviewed, reserve the entire gross credit. Never assume a tax rate.
    net = invoice.total - invoice.tax_amount
    pending = False
    for credit in reviewed_credits().filter(invoice=invoice):
        pending |= bool(invoice.tax_amount and credit.verified_tax is None)
        net -= credit.amount - (credit.verified_tax or 0)
    return max(Decimal("0.00"), net), pending


@transaction.atomic
def review_tax(user, region, pk, tax, reason, previous):
    from .controls import guard
    from .posting import active

    region = regions_for(user).select_for_update().get(pk=region.pk)
    credits = reviewed_credits().filter(invoice__region=region, invoice__status="issued",
                                       invoice__currency=region.currency, invoice__tax_amount__gt=0)
    credit = credits.filter(pk=pk).first()
    if not credit or not reason.strip() or len(reason) > 300:
        raise ValidationError("Select a regional credit and explain the tax split.")
    invoice = w.Invoice.objects.select_for_update().get(pk=credit.invoice_id)
    last = CreditTaxReview.objects.filter(credit=credit).order_by("-pk").first()
    if previous != (last.pk if last else 0):
        raise ValidationError("Someone already updated this credit. Refresh and check.")
    if tax < 0 or tax > credit.amount:
        raise ValidationError("Tax must be between zero and the credit total.")
    gross = credit.amount
    vat = tax
    for other in credits.filter(invoice=invoice).exclude(pk=pk):
        if other.verified_tax is not None:
            gross += other.amount
            vat += other.verified_tax
    if vat > invoice.tax_amount or gross - vat > invoice.total - invoice.tax_amount:
        raise ValidationError("Combined credit tax or net exceeds the invoice.")
    for day in active(region).filter(invoice=invoice).values_list("date", flat=True).distinct():
        guard(region, day)
    return CreditTaxReview.objects.create(credit=credit, tax=tax, actor=user, reason=reason.strip())


def machine_limits(invoice, lines):
    """Allocate the invoice discount in stable equipment order, preserving cents."""
    from web.invoice_sources import allocate_quote

    totals = defaultdict(lambda: Decimal("0"))
    manual = defaultdict(lambda: Decimal("0"))
    quotes = {}
    remaining = invoice.discount
    for line in lines:
        key = line.job_equipment_id
        totals[key] += line.line_total
        if line.quotation_line_id:
            source = line.quotation_line
            if source.quotation_id not in quotes:
                quotes[source.quotation_id] = allocate_quote(source.quotation)
            discount = quotes[source.quotation_id][source.pk][0]
            totals[key] -= discount
            remaining -= discount
        else:
            manual[key] += line.line_total
    base = sum(manual.values())
    if (not invoice.subtotal or sum(x.line_total for x in lines) != invoice.subtotal
            or not 0 <= remaining <= base
            or invoice.total - invoice.tax_amount != invoice.subtotal - invoice.discount):
        raise ValidationError("Check invoice lines, discount, tax and subtotal.")
    if remaining:
        cumulative = allocated = Decimal(0)
        for key in sorted(manual, key=lambda k: k or 0):
            cumulative += manual[key]
            through = (cumulative * remaining / base).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            totals[key] -= through - allocated
            allocated = through
    return dict(totals)


def approved_amc(machine):
    from django.utils import timezone
    coverage = machine.amc_coverage
    card = w.JobCompletionCard.objects.filter(job_equipment=machine).order_by("-version").first()
    if not (machine.job.job_type == "amc" and machine.status == "completed"
            and machine.job.status != "cancelled" and coverage
            and coverage.equipment_id == machine.equipment_id
            and coverage.contract.company_id == machine.job.company_id
            and card and card.status == "approved" and card.completed_at <= timezone.now()):
        raise ValidationError("AMC income requires matching coverage and an approved completed job card.")
    return card
