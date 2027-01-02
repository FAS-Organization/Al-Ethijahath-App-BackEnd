"""Read-only report formatting. Saved reports never query live records."""
import ast
from decimal import Decimal


VAT = "VAT movement · selected dates"
BILLING = "Billing and current balances"


def vat_rows(original, credits):
    # Credit notes use their own issue date, including credits on older invoices.
    reviewed = Decimal("0.00")
    pending = 0
    for taxable, amount in credits:
        if taxable and amount is None:
            pending += 1
        elif amount is not None:
            reviewed += amount
    return [
        ["Original invoice VAT", original],
        ["Reviewed credit VAT", reviewed],
        ["Credits awaiting VAT review", pending],
        ["Adjusted VAT", "Pending review" if pending else original - reviewed],
    ]


def fields(value, prefix=""):
    if isinstance(value, dict):
        for key, item in value.items():
            label = str(key).replace("_", " ")
            yield from fields(item, prefix + label[:1].upper() + label[1:] + " / ")
    elif isinstance(value, (tuple, list)):
        for index, item in enumerate(value, 1):
            yield from fields(item, prefix + str(index) + " / ")
    else:
        yield prefix[:-3] or "Note", "—" if value is None else str(value)


def readable(value):
    # Prior snapshots stored the Python string representation of a JSON object.
    if isinstance(value, str) and value.startswith(("{", "[")):
        try:
            if len(value) > 32000:
                raise ValueError
            value = ast.literal_eval(value)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return [("Legacy details", "See original saved record")]
    return list(fields(value))


def display_tables(data, *, workbook=False, summary=False):
    labels = {"Tax": "Original invoice VAT", "Billed ex tax": "Invoiced excluding VAT before credits"}
    for name, head, rows in data["tables"]:
        if summary and name not in (BILLING, VAT):
            continue
        if name == BILLING:
            rows = [[labels.get(k, k), v] for k, v in rows]
        if name == "Entry history" and head and head[-1] == "Details":
            items = []
            history = []
            for row in rows:
                pairs = readable(row[-1])
                if workbook:
                    items.extend([row[0], row[1], k, v] for k, v in pairs)
                    note = "See Entry details" if pairs else "—"
                else:
                    note = "\n".join(f"{k}: {v}" for k, v in pairs) or "—"
                history.append([*row[:-1], note])
            yield name, head, history
            if workbook:
                yield "Entry details", ["Date", "Reference", "Field", "Value"], items
        else:
            yield name, head, rows
