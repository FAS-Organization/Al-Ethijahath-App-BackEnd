"""Read-only operational billing and approved-expense totals, not a P&L ledger."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.db.models import Sum, OuterRef, Subquery, DecimalField, Value, Q, F, ExpressionWrapper
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.core.paginator import Paginator
from web.models import Region, Invoice, Payment, CreditNote, PendingServiceCharge
from .access import require_manager
from .models import Expense

ZERO = Decimal("0.00")


def regions_for(user):
    employee = require_manager(user)
    rows = Region.objects.order_by("name")
    return rows if employee.global_scope else rows.filter(pk=employee.region_id)


def amount_subquery(model, field, *conditions, **filters):
    money = DecimalField(max_digits=20, decimal_places=2)
    query = (model.objects.filter(*conditions, invoice=OuterRef("pk"), **filters).order_by()
             .values("invoice").annotate(total=Sum(field)).values("total"))
    return Coalesce(Subquery(query, output_field=money), Value(ZERO, output_field=money))


def overview_rows(user, start, end, region_id=None):
    rows = regions_for(user)
    if region_id is not None:
        rows = rows.filter(pk=region_id)
    totals = defaultdict(lambda: dict.fromkeys(
        ("billed", "billed_ex_tax", "tax", "collected", "credits",
         "receivable", "overdue", "pending", "approved_expenses", "unapproved_expenses"), ZERO))
    for region in rows:
        local = ZoneInfo(region.timezone)
        begin = datetime.combine(start, time.min, tzinfo=local)
        finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=local)
        today = timezone.localdate(timezone=local)
        issued = Invoice.objects.filter(region=region, status=Invoice.Status.ISSUED)
        for currency, billed, tax in (issued.filter(issue_date__range=(start, end))
                .values("currency").annotate(billed=Sum("total"), tax=Sum("tax_amount"))
                .values_list("currency", "billed", "tax")):
            totals[currency]["billed"] += billed
            totals[currency]["tax"] += tax
            totals[currency]["billed_ex_tax"] += billed - tax
        for currency, paid in (Payment.objects.filter(invoice__in=issued, status="posted",
                                                      paid_at__gte=begin, paid_at__lt=finish)
                .values("invoice__currency").annotate(total=Sum("amount"))
                .values_list("invoice__currency", "total")):
            totals[currency]["collected"] += paid
        for currency, credited in (CreditNote.objects.filter(invoice__in=issued,
                                                           issued_at__gte=begin, issued_at__lt=finish)
                .values("invoice__currency").annotate(total=Sum("amount"))
                .values_list("invoice__currency", "total")):
            totals[currency]["credits"] += credited
        balances = issued.annotate(paid=amount_subquery(Payment, "amount", status="posted"),
                                   credited=amount_subquery(CreditNote, "amount"))
        for currency, total, paid, credited, due in balances.values_list(
                "currency", "total", "paid", "credited", "due_date").iterator():
            balance = total - paid - credited
            totals[currency]["receivable"] += balance
            if due < today:
                totals[currency]["overdue"] += balance
        pending = awaiting_invoice([region.pk]).aggregate(total=Sum("amount"))["total"] or ZERO
        totals[region.currency]["pending"] += pending
        claims = Expense.objects.filter(region=region, incurred_on__range=(start, end))
        for state, key in (([Expense.Status.APPROVED], "approved_expenses"),
                           ([Expense.Status.PENDING, Expense.Status.CORRECTION], "unapproved_expenses")):
            for currency, total in claims.filter(status__in=state).values("currency").annotate(
                    total=Sum("amount")).values_list("currency", "total"):
                totals[currency][key] += total
    return [{"currency": currency, **amounts} for currency, amounts in sorted(totals.items())]


def awaiting_invoice(region_ids):
    """The same currently unbilled charges used in the operational totals."""
    return PendingServiceCharge.objects.filter(
        job_equipment__job__region_id__in=region_ids,
        published_at__lte=timezone.now(),
        settled_offline_at=None,
    ).filter(Q(invoice_line=None) | Q(invoice_line__invoice__status__in=["draft", "void"]))


OVERVIEW_SECTIONS = (
    ("billing", "Customer billing"),
    ("payments", "Payments received"),
    ("credits", "Credit notes"),
    ("expenses", "Employee expenses"),
    ("charges", "Charges awaiting invoice"),
)


def period_condition(regions, start, end, timestamp):
    # The date filters for timestamped records must use each region's timezone.
    condition = Q(pk__in=[])
    for region in regions:
        local = ZoneInfo(region.timezone)
        begin = datetime.combine(start, time.min, tzinfo=local)
        finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=local)
        condition |= Q(**{
            "invoice__region_id": region.pk,
            timestamp + "__gte": begin,
            timestamp + "__lt": finish,
        })
    return condition


def overview_records(user, start, end, region_id=None, section="billing", page=1):
    """Read-only, paginated source records with the same scope as overview_rows.

    Selected-period billing and collections are not an outstanding-balance
    equation: invoices may be paid in a later period. The billing rows therefore
    display lifetime amounts alongside their selected-period contributions.
    """
    regions = regions_for(user)
    if region_id is not None:
        regions = regions.filter(pk=region_id)
    regions = list(regions)
    ids = [region.pk for region in regions]
    issued = Invoice.objects.filter(region_id__in=ids, status=Invoice.Status.ISSUED)
    pay_period = period_condition(regions, start, end, "paid_at")
    credit_period = period_condition(regions, start, end, "issued_at")
    if section == "payments":
        records = Payment.objects.filter(
            pay_period, invoice__in=issued, status="posted"
        ).select_related("invoice__company", "invoice__region").order_by("-paid_at", "-pk")
    elif section == "credits":
        records = CreditNote.objects.filter(
            credit_period, invoice__in=issued
        ).select_related("invoice__company", "invoice__region").order_by("-issued_at", "-pk")
    elif section == "expenses":
        records = Expense.objects.filter(
            region_id__in=ids, incurred_on__range=(start, end),
            status__in=[Expense.Status.APPROVED, Expense.Status.PENDING, Expense.Status.CORRECTION],
        ).select_related(
            "employee__user", "region", "job_equipment__job__company", "vehicle"
        ).order_by("-incurred_on", "-pk")
    elif section == "charges":
        records = awaiting_invoice(ids).select_related(
            "job_equipment__job__company", "job_equipment__job__region",
            "invoice_line__invoice",
        ).order_by("-published_at", "-pk")
    else:
        records = issued.select_related(
            "company", "region", "job__site"
        ).annotate(
            total_paid=amount_subquery(Payment, "amount", status="posted"),
            total_credited=amount_subquery(CreditNote, "amount"),
            period_paid=amount_subquery(Payment, "amount", pay_period, status="posted"),
            period_credited=amount_subquery(CreditNote, "amount", credit_period),
        ).annotate(
            current_balance=ExpressionWrapper(
                F("total") - F("total_paid") - F("total_credited"),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            )
        ).filter(
            Q(issue_date__range=(start, end)) |
            Q(period_paid__gt=ZERO) | Q(period_credited__gt=ZERO) | ~Q(current_balance=ZERO)
        ).order_by("-issue_date", "-pk")
    result = Paginator(records, 15).get_page(page)
    items = list(result.object_list)
    result.object_list = items
    for item in items:
        if section == "payments":
            item.regional_date = item.paid_at.astimezone(ZoneInfo(item.invoice.region.timezone)).date()
        elif section == "credits":
            item.regional_date = item.issued_at.astimezone(ZoneInfo(item.invoice.region.timezone)).date()
        elif section == "charges":
            item.regional_date = item.published_at.astimezone(ZoneInfo(item.job_equipment.job.region.timezone)).date()
        elif section == "billing":
            item.billed_in_period = start <= item.issue_date <= end
            item.overdue = item.current_balance > ZERO and item.due_date < timezone.localdate(
                timezone=ZoneInfo(item.region.timezone)
            )
    return result
