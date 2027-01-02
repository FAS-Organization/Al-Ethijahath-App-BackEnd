from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from django import forms
from django.views.decorators.http import require_GET
from .workspace import scope, Range
from .views import page
from .statements import statement, margin
from .exports import export
from .forms import region_today


def activity(data):
    return next(t[2] for t in data["tables"] if t[0] == "Activity")


def analyse(rows, target, category):
    lines = [
        v
        for v in rows
        if (not target or target in v[-1].split(" / "))
        and (not category or category == v[2])
    ]
    sums = defaultdict(lambda: Decimal("0.00"))
    costs = defaultdict(lambda: Decimal("0.00"))
    for _, ref, label, account, value, group in lines:
        sums[account] += value
        if account in ("Direct", "Operating", "Other costs"):
            costs[label] += value
    gross = sums["Revenue"] - sums["Direct"]
    net = gross - sums["Operating"] + sums["Other income"] - sums["Other costs"]
    return (
        dict(
            Revenue=sums["Revenue"],
            Direct=sums["Direct"],
            Gross=gross,
            Operating=sums["Operating"],
            OtherIncome=sums["Other income"],
            OtherCosts=sums["Other costs"],
            Net=net,
        ),
        lines,
        costs,
    )


@require_GET
def compare(request, region_id):
    r = scope(request, region_id)
    today = region_today(r)
    form = Range(
        request.GET
        if "start" in request.GET
        else {"start": today.replace(day=1), "end": today}
    )
    ctx = dict(form=form, r=r)
    if form.is_valid():
        a, b = form.cleaned_data["start"], form.cleaned_data["end"]
        delta = b - a + timedelta(days=1)
        if a.year < 1900:
            form.add_error("start", "Choose a year from 1900 onwards.")
        else:
            now = activity(statement(request.user, r, a, b))
            old = activity(statement(request.user, r, a - delta, a - timedelta(days=1)))
            target = request.GET.get("target", "")
            category = request.GET.get("category", "")
            ctx.update(
                target=target,
                category=category,
                targets=sorted(
                    {t for row in now + old for t in row[-1].split(" / ") if t}
                ),
                categories=sorted({row[2] for row in now + old}),
            )
            values, lines, costs = analyse(now, target, category)
            previous, earlier, prior_costs = analyse(old, target, category)
            labels = {"OtherIncome": "Other income", "OtherCosts": "Other costs"}
            metrics = [[labels.get(k, k), v, previous[k], v - previous[k]] for k, v in values.items()]
            spend = [
                [k, costs[k], prior_costs[k], costs[k] - prior_costs[k]]
                for k in sorted(set(costs) | set(prior_costs))
            ]
            limit = max([abs(x) for row in metrics + spend for x in row[1:3]] + [1])
            caption = f"{r.name} · {r.currency} · {a} to {b} vs {a-delta} to {a-timedelta(days=1)}"
            ctx.update(caption=caption, rows=metrics + spend, limit=limit, lines=lines)
            if request.GET.get("format"):
                cols = ["Metric", "Selected", "Previous", "Change"]
                head = ["Date", "Reference", "Category", "Account", "Amount", "Group"]
                return export(
                    dict(
                        title=caption,
                        summary=[[row[0], row[1]] for row in metrics],
                        warnings=[
                            f"Filter · {target or 'All'} / {category or 'All'}. Filtered contributions exclude unrelated entries."
                        ],
                        tables=[
                            ["Comparison", cols, metrics],
                            ["Costs", cols, spend],
                            ["Selected activity", head, lines],
                            ["Previous activity", head, earlier],
                        ],
                    ),
                    request.GET["format"],
                )
    return page(request, "compare.html", "Compare activity", **ctx)
