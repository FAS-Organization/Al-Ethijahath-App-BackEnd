"""Read-only presentation of the regional statement, including saved JSON copies."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal


def periods(today):
    first = today.replace(day=1)
    previous = first - timedelta(days=1)
    return [
        ("Month to date", first, today),
        ("Last month", previous.replace(day=1), previous),
        ("Quarter to date", first.replace(month=1 + 3 * ((today.month - 1) // 3)), today),
        ("Year to date", first.replace(month=1), today),
    ]


def dashboard(data):
    if not data:
        return {}
    metrics = dict(data["summary"])
    tables = {name: rows for name, _, rows in data["tables"]}
    costs = defaultdict(Decimal)
    for _, _, label, account, amount, _ in tables.get("Activity", []):
        if account in ("Operating", "Direct", "Other costs"):
            costs[account, label] += Decimal(str(amount))
    expense_rows = [
        [account, label, amount]
        for (account, label), amount in sorted(costs.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    paid = sum((Decimal(str(row[4])) for row in tables.get("Payments received", [])), Decimal(0))
    trend = tables.get("Monthly trend", [])
    scale = max([abs(Decimal(str(row[5]))) for row in trend] + [Decimal("0.01")])
    return {
        "revenue": metrics.get("Recognized revenue"),
        "gross": metrics.get("Gross profit"),
        "net": metrics.get("Net profit"),
        "gross_margin": metrics.get("Gross margin"),
        "net_margin": metrics.get("Net margin"),
        "paid": paid,
        "costs": expense_rows,
        "trend": [
            (row[0], row[1], row[5], int(abs(Decimal(str(row[5]))) * 100 / scale))
            for row in trend
        ],
    }
