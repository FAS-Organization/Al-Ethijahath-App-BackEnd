"""Read-only operational billing and approved-expense totals, not a P&L ledger."""
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from django.db.models import Sum, OuterRef, Subquery, DecimalField, Value, Q, F
from django.db.models.functions import Coalesce
from django.utils import timezone
from web.models import Region, Invoice, Payment, CreditNote, PendingServiceCharge
from .access import require_manager
from .models import Expense

ZERO = Decimal("0.00")


def regions_for(user):
    employee = require_manager(user)
    rows = Region.objects.order_by("name")
    return rows if employee.global_scope else rows.filter(pk=employee.region_id)


def amount_subquery(model, field, **filters):
    money = DecimalField(max_digits=20, decimal_places=2)
    query = (model.objects.filter(invoice=OuterRef("pk"), **filters).order_by()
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
        pending = PendingServiceCharge.objects.filter(
            job_equipment__job__region=region, published_at__lte=timezone.now(),
            settled_offline_at=None).filter(
                Q(invoice_line=None) | Q(invoice_line__invoice__status__in=["draft", "void"])
            ).aggregate(total=Sum("amount"))["total"] or ZERO
        totals[region.currency]["pending"] += pending
        claims = Expense.objects.filter(region=region, incurred_on__range=(start, end))
        for state, key in (([Expense.Status.APPROVED], "approved_expenses"),
                           ([Expense.Status.PENDING, Expense.Status.CORRECTION], "unapproved_expenses")):
            for currency, total in claims.filter(status__in=state).values("currency").annotate(
                    total=Sum("amount")).values_list("currency", "total"):
                totals[currency][key] += total
    return [{"currency": currency, **amounts} for currency, amounts in sorted(totals.items())]
