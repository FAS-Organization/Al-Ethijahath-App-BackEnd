"""A single, regional, provisional statement feeds the dashboard and both exports."""

from collections import defaultdict
from datetime import timedelta, time, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal as D
from django.db.models import Sum
from django.db.models import Q
from web import models as w
from .models import Expense, Entry, Vehicle, plate_key
from .posting import active, cash, ZERO
from .accuracy import credit_balance, reviewed_credits
from .presentation import VAT, vat_rows
from .reporting import overview_rows, regions_for


def margin(profit, revenue):
    return str(cash(profit * 100 / revenue)) + "%" if revenue else "—"


def period_activity(active_rows, claims, start, end, line, warnings):
    """Feed one calculation of recognized activity to both financial views."""
    if claims.filter(status__in=["pending", "correction"]).exists():
        warnings.add("Employee expenses await review.")
    for x in claims.filter(status="approved").select_related(
        "employee", "subcategory", "job_equipment__job"
    ):
        line(
            x.incurred_on,
            str(x),
            str(x.subcategory or x.get_category_display()),
            "Direct" if x.job_equipment else "Operating",
            x.amount,
            machine=x.job_equipment,
            vehicle=plate_key(x.vehicle_number),
            employee=x.employee,
        )
    mapping = {
        "earned": "Revenue",
        "use": "Direct",
        "direct": "Direct",
        "labour": "Direct",
        "overhead": "Operating",
        "payroll": "Operating",
        "income": "Other income",
        "other": "Other costs",
    }
    for e in active_rows.filter(date__range=(start, end)).select_related(
        "invoice__job", "machine__job", "contract", "rental__order", "employee", "source"
    ):
        amount = e.amount
        if e.invoice_id:
            if e.invoice.status != "issued":
                warnings.add(f"{e.reference} excluded. Invoice is no longer issued.")
                continue
            # Allocate the remaining ceiling in chronological order across all periods.
            previous = (
                active_rows.filter(invoice=e.invoice)
                .filter(Q(date__lt=e.date) | Q(date=e.date, pk__lt=e.pk))
                .aggregate(s=Sum("amount"))["s"]
                or ZERO
            )
            amount = min(e.amount, max(ZERO, credit_balance(e.invoice)[0] - previous))
            if amount != e.amount:
                warnings.add(
                    f"{e.reference} limited after credits. Review earlier periods."
                )
        line(
            e.date,
            e.reference,
            e.details.get("category") or e.get_kind_display(),
            mapping.get(e.kind, "Memo"),
            amount,
            e.machine,
            e.contract,
            e.rental,
            e.invoice.job if e.invoice else None,
            employee=e.employee,
        )
        if e.kind == "labour":
            line(
                e.date,
                e.reference,
                "Salary moved to direct costs",
                "Operating",
                -amount,
                employee=e.employee,
            )


def financial_summary(totals):
    """Keep the calculation of net profit identical for every report."""
    r = totals["Revenue"]
    g = r - totals["Direct"]
    op = g - totals["Operating"]
    n = op + totals["Other income"] - totals["Other costs"]
    return [
        ["Recognized revenue", r],
        ["Direct costs", totals["Direct"]],
        ["Gross profit", g],
        ["Gross margin", margin(g, r)],
        ["Operating costs", totals["Operating"]],
        ["Operating profit", op],
        ["Other income", totals["Other income"]],
        ["Other costs", totals["Other costs"]],
        ["Net profit", n],
        ["Net margin", margin(n, r)],
    ]


def overview_profit_rows(user, start, end, region_id=None):
    """Summarize permitted regions by currency without building detail reports.

    Reuse the same activity and profit logic as statement(), not invoice receipts
    or memo entries. Do not convert currencies or read other regions.
    """
    regions = regions_for(user)
    if region_id is not None:
        regions = regions.filter(pk=region_id)
    buckets = defaultdict(lambda: defaultdict(lambda: ZERO))
    region_groups = defaultdict(list)
    for region in regions:
        totals = buckets[region.currency]
        region_groups[region.currency].append(region)

        def collect(date, ref, category, account, value, *args, **kwargs):
            totals[account] += value

        claims = Expense.objects.filter(
            region=region, currency=region.currency, incurred_on__range=(start, end)
        )
        period_activity(
            active(region).filter(currency=region.currency),
            claims, start, end, collect, set(),
        )

    rows = []
    for currency, totals in sorted(buckets.items()):
        summary = dict(financial_summary(totals))
        net = summary["Net profit"]
        rows.append(dict(
            currency=currency,
            regions=region_groups[currency],
            revenue=summary["Recognized revenue"],
            direct=summary["Direct costs"],
            operating=summary["Operating costs"],
            other_costs=summary["Other costs"],
            total_costs=summary["Direct costs"] + summary["Operating costs"] + summary["Other costs"],
            other_income=summary["Other income"],
            net=net,
            has_activity=any(summary[key] for key in (
                "Recognized revenue", "Direct costs", "Operating costs", "Other costs", "Other income"
            )),
            result="profit" if net > ZERO else "loss" if net < ZERO else "even",
        ))
    return rows


def statement(user, region, start, end):
    region = regions_for(user).get(pk=region.pk)
    currency = region.currency
    active_rows = active(region).filter(currency=currency)
    journal = Entry.objects.filter(
        region=region, currency=currency, date__range=(start, end)
    )
    warnings = set()
    totals = defaultdict(lambda: ZERO)
    transactions = []
    groups = defaultdict(lambda: defaultdict(lambda: ZERO))
    monthly = defaultdict(lambda: defaultdict(lambda: ZERO))

    job_rows = {}

    def line(
        date,
        ref,
        category,
        account,
        value,
        machine=None,
        contract=None,
        rental=None,
        job=None,
        vehicle=None,
        employee=None,
    ):
        if machine:
            job = machine.job
            if not contract and machine.amc_coverage_id and job.job_type == "amc":
                contract = machine.amc_coverage.contract
        company = (
            rental.order.company
            if rental
            else contract.company if contract else job.company if job else None
        )
        targets = []
        if company:
            targets.append(f"Customer {company.pk} · {company.name}")
        if job and not rental:
            job_rows[job.pk] = job.company.name
            targets.extend(
                [
                    f"Job {job.pk}",
                    f"Site {job.site_id} · {job.site.name}",
                    f"Service · {job.get_job_type_display()}",
                ]
            )
        if machine:
            targets.extend(
                [
                    f"Machine {machine.reference}",
                    f"Equipment {machine.equipment_id} · {machine.equipment}",
                ]
            )
        if contract:
            targets.append(f"AMC {contract.contract_number}")
        if rental:
            targets.extend(
                [
                    f"Rental {rental.order_id} · line {rental.pk} · {rental.name_snapshot}",
                    f"Rental item {rental.item_id} · {rental.name_snapshot}",
                ]
            )
        if vehicle:
            targets.append(f"Vehicle {vehicle}")
        if employee:
            targets.append(f"Employee {employee.employee_id}")
        for name in targets:
            groups[name][account] += value
        totals[account] += value
        monthly[date.strftime("%Y-%m")][account] += value
        transactions.append(
            [str(date), ref, category, account, value, " / ".join(targets)]
        )

    claims = Expense.objects.filter(
        region=region, currency=currency, incurred_on__range=(start, end)
    )
    period_activity(active_rows, claims, start, end, line, warnings)
    local = ZoneInfo(region.timezone)
    begin = datetime.combine(start, time.min, tzinfo=local)
    stop = datetime.combine(end + timedelta(days=1), time.min, tzinfo=local)
    payments = [
        [
            str(x.paid_at.astimezone(local).date()),
            x.invoice.number,
            x.invoice.job_id,
            x.method,
            x.amount,
        ]
        for x in w.Payment.objects.filter(
            invoice__region=region,
            invoice__currency=currency,
            invoice__status="issued",
            status="posted",
            paid_at__gte=begin,
            paid_at__lt=stop,
        ).select_related("invoice")
    ]
    payroll = []
    for x in active_rows.filter(kind="payroll", date__lte=end).select_related(
        "employee"
    ):
        changes = active_rows.filter(source=x, date__lte=end)
        paid = (
            changes.filter(kind="salary_paid").aggregate(s=Sum("amount"))["s"] or ZERO
        )
        allocated = (
            changes.filter(kind="labour").aggregate(s=Sum("amount"))["s"] or ZERO
        )
        due = D(x.details["take_home"]) - paid
        if x.date >= start or due:
            payroll.append(
                [
                    str(x.date),
                    x.employee.employee_id,
                    x.amount,
                    allocated,
                    D(x.details["take_home"]),
                    paid,
                    due,
                ]
            )
    rentals = []
    for x in w.RentalOrderLine.objects.filter(
        order__region=region,
        item__region=region,
        order__status__in=["confirmed", "completed"],
    ).select_related("order__company"):
        qty = x.confirmed_quantity
        rentals.append(
            [
                x.order_id,
                x.order.company.name,
                x.name_snapshot,
                qty,
                x.returned_quantity,
                qty - x.returned_quantity if qty is not None else "Check",
            ]
        )
    quotes = []
    for q in (
        w.Quotation.objects.filter(
            region=region,
            currency=currency,
            status="approved",
            next_version__isnull=True,
        )
        .select_related("job_equipment")
        .prefetch_related("lines")
    ):
        estimated = sum(
            (cash(item.quantity * item.internal_unit_cost) for item in q.lines.all()),
            ZERO,
        )
        key = f"Machine {q.job_equipment.reference}"
        cost = groups.get(key, {}).get("Direct", ZERO)
        quotes.append(
            [
                q.number,
                q.version,
                q.job_equipment.reference,
                q.total,
                estimated or "Check",
                cost or "Check",
            ]
        )
        if estimated and cost > estimated:
            warnings.add(f"{key} · period direct costs exceed the quote estimate.")
    fleet = defaultdict(lambda: [ZERO, ZERO, ZERO, ZERO])
    for x in claims.filter(status="approved").exclude(vehicle_number=""):
        slot = fleet[(plate_key(x.vehicle_number), x.incurred_on.strftime("%Y-%m"))]
        slot[0] += x.amount
        if x.category == "fuel":
            slot[1] += x.amount
            slot[3] += x.litres or ZERO
        if x.category in ("vehicle_maintenance", "vehicle_repair"):
            slot[2] += x.amount
    vehicles = [
        [plate, m, total, fuel, service, litres or "—"]
        for (plate, m), (total, fuel, service, litres) in fleet.items()
    ]
    vehicles.sort(key=lambda row: row[2], reverse=True)
    coverage = []
    for c in w.AMCEquipmentCoverage.objects.filter(
        contract__company__region=region, start_date__lte=end, end_date__gte=start
    ).select_related("contract", "equipment"):
        visits = w.ServiceAppointment.objects.filter(
            job_equipment__job__region=region,
            job_equipment__amc_coverage=c,
            status="completed",
            scheduled_start__gte=begin,
            scheduled_start__lt=stop,
        ).count()
        coverage.append(
            [
                c.contract.contract_number,
                str(c.equipment),
                str(c.start_date),
                str(c.end_date),
                visits,
            ]
        )
    invoices = []
    allocation = []
    for x in active_rows.filter(kind="earned", date__range=(start, end)).select_related(
        "invoice", "rental", "contract"
    ):
        allocation.append(
            [
                str(x.date),
                x.reference,
                x.invoice.number,
                x.invoice.get_status_display(),
                x.amount,
                x.contract.contract_number if x.contract else "—",
                x.rental_id or "—",
            ]
        )
    for x in active_rows.filter(kind="purchase", date__lte=end):
        consumed = active_rows.filter(kind="use", source=x, date__lte=end)
        units = sum(D(i.details["quantity"]) for i in consumed)
        remaining = D(x.details["quantity"]) - units
        if remaining > 0 and x.date >= start:
            warnings.add(
                f"{x.reference} · {remaining} units in stock. Confirm use before reporting."
            )
    if Vehicle.objects.filter(region=region, state="pending").exists():
        warnings.add("Vehicle assignments await review.")

    for inv in w.Invoice.objects.filter(
        region=region, currency=currency, status="issued"
    ).select_related("job"):
        paid = (
            w.Payment.objects.filter(invoice=inv, status="posted").aggregate(
                s=Sum("amount")
            )["s"]
            or ZERO
        )
        credited = (
            w.CreditNote.objects.filter(invoice=inv).aggregate(s=Sum("amount"))["s"]
            or ZERO
        )
        balance = inv.total - paid - credited
        earned = (
            active_rows.filter(invoice=inv, date__lte=end).aggregate(s=Sum("amount"))[
                "s"
            ]
            or ZERO
        )
        ceiling, unverified = credit_balance(inv)
        if inv.issue_date <= end and ceiling != earned:
            warnings.add(
                f"{inv.number} · review allocation. Available {ceiling}, entered {earned}."
            )
        if unverified and inv.issue_date <= end:
            warnings.add(
                f"{inv.number} · confirm credit VAT in Monthly controls. Unverified credits withheld in full."
            )
        if balance or start <= inv.issue_date <= end:
            invoices.append(
                [
                    inv.number,
                    inv.job_id,
                    str(inv.issue_date),
                    inv.total,
                    paid,
                    credited,
                    balance,
                ]
            )
    materials = []
    for q in w.QuotationLine.objects.filter(
        quotation__region=region,
        quotation__currency=currency,
        quotation__status="approved",
        quotation__next_version__isnull=True,
        category="part",
    ).select_related("quotation__job_equipment"):
        usage = active_rows.filter(kind="use", quote_line=q, date__lte=end)
        qty = sum(D(x.details["quantity"]) for x in usage)
        actual = usage.aggregate(s=Sum("amount"))["s"]
        if qty < q.quantity:
            warnings.add(
                f"Machine {q.quotation.job_equipment.reference} · review actual use for part #{q.pk}."
            )
        sale = cash(qty * q.unit_price)
        materials.append(
            [
                q.quotation.job_equipment.reference,
                q.pk,
                q.quantity,
                q.internal_unit_cost,
                q.unit_price,
                qty,
                actual if actual else "Missing",
                sale - actual if actual else "—",
            ]
        )
    month = start.replace(day=1)
    staff = set(
        w.EmployeeProfile.objects.filter(
            region=region, user__is_active=True
        ).values_list("employee_id", flat=True)
    )
    while month <= end:
        missing = staff - set(
            active_rows.filter(kind="payroll", date=month).values_list(
                "employee__employee_id", flat=True
            )
        )
        if missing:
            warnings.add(
                f"{month:%Y-%m} · check salary coverage for "
                + ", ".join(sorted(missing))
            )
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    summary = financial_summary(totals)
    breakdown = []
    for key, v in sorted(groups.items()):
        diff = v["Revenue"] - v["Direct"]
        status = (
            "Cost only"
            if key.startswith(("Employee ", "Vehicle "))
            else (
                "Awaiting cost review"
                if not v["Direct"]
                else "Loss" if diff < 0 else "Break-even" if not diff else "Positive"
            )
        )
        if status == "Loss" and key.startswith("Job "):
            warnings.add(key + " · direct costs exceed recorded revenue.")
        breakdown.append(
            [
                key,
                v["Revenue"],
                v["Direct"],
                v["Operating"],
                diff if status != "Cost only" else "—",
                margin(diff, v["Revenue"]),
                status,
            ]
        )
    # Received cash is shown alongside the period contribution, never added to it.
    receipts = defaultdict(lambda: ZERO)
    for payment in payments:
        receipts[payment[2]] += payment[4]
    for job_id, name in w.ServiceJob.objects.filter(
        region=region, pk__in=receipts
    ).values_list("pk", "company__name"):
        job_rows[job_id] = name
    job_summary = []
    for job_id, company_name in sorted(job_rows.items()):
        part = groups[f"Job {job_id}"]
        gross = part["Revenue"] - part["Direct"]
        job_summary.append([
            f"Job {job_id}", company_name, receipts[job_id], part["Revenue"],
            part["Direct"], gross, margin(gross, part["Revenue"]),
        ])
    trend = []
    for m, v in sorted(monthly.items()):
        gross = v["Revenue"] - v["Direct"]
        trend.append(
            [
                m,
                v["Revenue"],
                v["Direct"],
                gross,
                v["Operating"],
                gross - v["Operating"] + v["Other income"] - v["Other costs"],
            ]
        )
    billing = [
        [k.replace("_", " ").capitalize(), v]
        for row in overview_rows(user, start, end, region.pk)
        if row["currency"] == currency
        for k, v in row.items()
        if k != "currency"
    ]
    credits = reviewed_credits().filter(
        invoice__region=region, invoice__currency=currency, invoice__status="issued",
        issued_at__gte=begin, issued_at__lt=stop,
    ).values_list("invoice__tax_amount", "verified_tax")
    vat = vat_rows(dict(billing).get("Tax", ZERO), credits)
    audit = [
        [
            str(e.date),
            e.reference,
            e.get_kind_display(),
            e.description,
            e.amount,
            e.actor_id,
            str(e.created)[:19],
            e.details,
        ]
        for e in journal.order_by("date", "pk")
    ]
    peak = max([max(row[1], row[2] + row[4]) for row in trend] + [D("0.01")])
    chart = [
        [
            row[0],
            row[1],
            row[2] + row[4],
            int(100 * row[1] / peak),
            int(100 * (row[2] + row[4]) / peak),
        ]
        for row in trend
    ]
    return dict(
        chart=chart,
        title=f"Al Ethijahath · {region.name} · {currency} · {start} to {end}",
        summary=summary,
        warnings=sorted(warnings),
        tables=[
            [
                "Job profitability · selected dates (provisional)",
                ["Job", "Customer", "Cash received", "Revenue", "Direct costs", "Gross profit", "Margin"],
                job_summary,
            ],
            [
                "Entered allocations before credit limits",
                [
                    "Date",
                    "Reference",
                    "Invoice",
                    "Status",
                    "Entered",
                    "Contract",
                    "Rental line",
                ],
                allocation,
            ],
            [
                "Monthly trend",
                ["Month", "Revenue", "Direct", "Gross", "Operating", "Net"],
                trend,
            ],
            [
                "Profitability by dimension",
                [
                    "Group",
                    "Revenue",
                    "Direct",
                    "Operating",
                    "Gross",
                    "Margin",
                    "Review",
                ],
                breakdown,
            ],
            [
                "Activity",
                ["Date", "Reference", "Category", "Account", "Amount", "Allocation"],
                sorted(transactions),
            ],
            [VAT, ["Metric", "Value"], vat],
            ["Billing and current balances", ["Metric", "Value"], billing],
            [
                "Issued in period or still open · balances today",
                ["Invoice", "Job", "Issued", "Total", "Paid", "Credit", "Open"],
                invoices,
            ],
            [
                "Approved parts through end date",
                [
                    "Machine",
                    "Line",
                    "Quoted qty",
                    "Est. unit",
                    "Sale unit",
                    "Used",
                    "Actual",
                    "Quoted spread",
                ],
                materials,
            ],
            [
                "Payments received",
                ["Date", "Invoice", "Job", "Method", "Amount"],
                payments,
            ],
            [
                "Payroll through end date",
                [
                    "Month",
                    "Employee",
                    "Cost",
                    "Allocated",
                    "Net pay",
                    "Paid",
                    "Remaining",
                ],
                payroll,
            ],
            [
                "Vehicle claims by month",
                ["Vehicle", "Month", "Total", "Fuel", "Maintenance", "Recorded litres"],
                vehicles,
            ],
            [
                "Current approved estimates",
                ["Quote", "Version", "Machine", "Total", "Estimate", "Period direct"],
                quotes,
            ],
            [
                "Current rental quantities",
                ["Order", "Customer", "Item", "Confirmed", "Returned", "Out"],
                rentals,
            ],
            [
                "AMC coverage",
                [
                    "Contract",
                    "Machine",
                    "Start",
                    "End",
                    "Completed visits by scheduled date",
                ],
                coverage,
            ],
            [
                "Entry history",
                [
                    "Date",
                    "Reference",
                    "Type",
                    "Description",
                    "Amount",
                    "User ID",
                    "UTC",
                    "Details",
                ],
                audit,
            ],
        ],
    )
