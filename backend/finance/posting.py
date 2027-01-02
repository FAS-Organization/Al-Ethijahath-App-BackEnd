"""Manager postings. Money moves only through validated, region-locked transactions."""

from decimal import Decimal as D, ROUND_HALF_UP
from uuid import uuid4
from django import forms
from django.db import transaction
from django.db.models import Sum
from django.core.exceptions import ValidationError
from web import models as w
from .accuracy import approved_amc, credit_balance, machine_limits
from .models import Entry, KINDS, Receipt
from .forms import region_today, validate_file
from .reporting import regions_for

ZERO = D("0.00")


def cash(amount):
    return amount.quantize(D(".01"), rounding=ROUND_HALF_UP)


def active(region):
    rows = Entry.objects.filter(region=region)
    return rows.exclude(kind="reverse").exclude(
        pk__in=rows.filter(kind="reverse").values("source_id")
    )


def cap(invoice):
    return credit_balance(invoice)[0]


def money(required=False, places=2):
    return forms.DecimalField(
        required=required,
        max_digits=16,
        decimal_places=places,
        min_value=D(1).scaleb(-places) if required else ZERO,
    )


def day():
    return forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))


TARGET = "machine contract rental"
FIELDS = {
    "purchase": "supplier quantity unit_cost freight quote_line exception",
    "use": "source quantity " + TARGET,
    "payroll": "employee basic allowances overtime bonus employer deductions",
    "salary_paid": "source amount method",
    "labour": "source amount " + TARGET,
    "direct": "amount supplier method " + TARGET,
    "overhead": "amount category supplier method",
    "other": "amount category supplier method",
    "capital": "amount supplier method",
    "income": "amount category",
    "earned": "invoice amount " + TARGET,
    "terms": "contract rental amount start end rate units",
    "reverse": "source",
}
LINKS = "source machine contract rental employee invoice quote_line".split()
PARENTS = {"use": "purchase", "labour": "payroll", "salary_paid": "payroll"}


class Posting(forms.Form):
    date = day()
    reference = forms.CharField(
        max_length=90,
        help_text="Unique regional reference. Use a line suffix for multi-line supplier invoices.",
    )
    description = forms.CharField(
        max_length=300, label="Description or reversal reason"
    )
    evidence = forms.FileField(required=False)
    confirm = forms.BooleanField(
        label="I checked the source, period and amount. This entry is not already counted."
    )
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def __init__(self, *args, region, kind, **kwargs):
        super().__init__(*args, **kwargs)
        self.region, self.kind = region, kind
        self.fields["date"].initial = (
            region_today(region).replace(day=1)
            if kind == "payroll"
            else region_today(region)
        )
        sources = active(region).filter(currency=region.currency)
        if kind in PARENTS:
            sources = sources.filter(kind=PARENTS[kind])
        choices = {
            "machine": w.JobEquipment.objects.filter(job__region=region),
            "contract": w.AMCContract.objects.filter(company__region=region).exclude(
                status="draft"
            ),
            "rental": w.RentalOrderLine.objects.filter(
                order__region=region,
                order__status__in=["confirmed", "completed"],
                item__region=region,
            ),
            "invoice": w.Invoice.objects.filter(
                region=region, status="issued", currency=region.currency
            ),
            "quote_line": w.QuotationLine.objects.filter(
                quotation__region=region,
                quotation__currency=region.currency,
                quotation__status="approved",
                quotation__next_version__isnull=True,
            ),
            "employee": w.EmployeeProfile.objects.filter(region=region),
            "source": sources.order_by("-date"),
        }
        extra = FIELDS[kind].split()
        for key in extra:
            if key in choices:
                field = forms.ModelChoiceField(
                    queryset=choices[key],
                    required=key in ("source", "invoice", "employee"),
                )
            elif key in ("start", "end"):
                field = day()
            elif key in ("supplier", "method", "exception", "category", "units"):
                field = forms.CharField(
                    max_length=160, required=key in ("supplier", "category")
                )
            else:
                field = money(
                    key in ("amount", "quantity", "unit_cost", "basic"),
                    3 if key == "quantity" else 2,
                )
            if key == "category" and kind == "overhead":
                field.widget.attrs["list"] = "operating-categories"
            self.fields[key] = field
        if kind == "earned":
            self.fields["amount"].required = False
            self.fields["rental"].label_from_instance = lambda x: (
                f"RNT-{x.order_id} · {x.order.company.name} · {x.name_snapshot} "
                f"({x.confirmed_quantity} confirmed, {x.returned_quantity} returned)"
            )
            self.fields["rental"].queryset = choices["rental"].select_related("order__company")
        self.order_fields(
            ["date", "reference", "description", *extra, "evidence", "confirm", "token"]
        )
        hints = {
            "exception": "Explain and approve missing purchase proof here.",
            "units": "Pricing basis, e.g. per machine per day.",
            "method": "Payment status, method and date",
            "source": "Choose an earlier entry.",
            "machine": "For a direct job cost, select the job equipment.",
            "amount": (
                "Enter the net amount. Leave blank only for a whole invoice earned by one rental line." if kind == "earned" else ""
            ),
        }
        for key, hint in hints.items():
            if key in self.fields:
                self.fields[key].help_text = hint

    def clean_evidence(self):
        f = self.cleaned_data["evidence"]
        return validate_file(f) if f else None

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        if data["date"] > region_today(self.region):
            raise ValidationError("Choose today or earlier.")
        if self.kind == "purchase" and not (
            data.get("evidence") or data.get("exception")
        ):
            raise ValidationError("Attach supplier evidence or explain the exception.")
        if self.kind == "terms" and data["start"] > data["end"]:
            raise ValidationError("Check the agreement dates.")
        if self.kind == "payroll" and data["date"].day != 1:
            raise ValidationError("Choose the first day of the salary month.")
        data["reference"] = data["reference"].upper()
        return data


def check(ok, message):
    if not ok:
        raise ValidationError(message)


def build(region, kind, d, user, *, automated=False):
    rows = active(region)
    date = d["date"]
    e = Entry(
        kind=kind,
        region=region,
        currency=region.currency,
        actor=user,
        date=date,
        token=d["token"],
        reference=d["reference"],
        description=d["description"],
        amount=d.get("amount"),
        **{k: d.get(k) for k in LINKS}
    )
    meta = {
        k: str(d[k])
        for k in FIELDS[kind].split()
        if k not in LINKS and d.get(k) is not None
    }
    e.details = meta
    for field in LINKS:
        if getattr(e, field + "_id"):
            meta[field + "_id"] = getattr(e, field + "_id")
    if e.invoice:
        meta["invoice_number"] = e.invoice.number
    if e.source:
        meta["source_reference"] = e.source.reference
    if e.employee:
        meta["employee_code"] = e.employee.employee_id
    if e.machine and e.machine.amc_coverage_id and e.machine.job.job_type == "amc":
        linked = e.machine.amc_coverage.contract
        check(
            linked.company_id == e.machine.job.company_id
            and linked.company.region_id == region.pk,
            "Check AMC region.",
        )
        check(
            not e.contract or linked == e.contract,
            "Contract does not match the machine.",
        )
        e.contract = linked
    if e.machine and e.contract:
        check(
            e.machine.amc_coverage_id
            and e.machine.amc_coverage.contract_id == e.contract_id,
            "Choose matching coverage.",
        )
    if e.rental:
        check(not (e.machine or e.contract), "Use one allocation target.")
        meta.update(
            confirmed=e.rental.confirmed_quantity, returned=e.rental.returned_quantity
        )
    if kind in ("direct", "use", "labour", "terms"):
        check(e.machine or e.contract or e.rental, "Choose equipment, AMC or rental.")
    if e.source:
        s = e.source
        check(date >= s.date, "Entry precedes its source.")
        if kind in ("labour", "use") and not automated:
            auto = rows.filter(kind=kind, source=s, machine=e.machine,
                               details__automation__isnull=False)
            if kind == "use" and s.quote_line_id:
                auto = rows.filter(kind=kind, quote_line_id=s.quote_line_id,
                                   details__automation__isnull=False)
            check(not auto.exists(), "Automatic allocation already exists. Review or reverse it first.")
        children = rows.filter(source=s)
        same = children.filter(kind=kind)
        allocated = same.aggregate(s=Sum("amount"))["s"] or ZERO
        if kind == "reverse":
            check(not children.exists(), "Reverse dependent entries first.")
            check(s.kind != "payroll", "Payroll corrections require a separate review.")
            e.amount = s.amount
        if kind in ("labour", "salary_paid"):
            limit = s.amount if kind == "labour" else D(s.details["take_home"])
            check(
                allocated + e.amount <= limit, "Amount exceeds the remaining balance."
            )
            if kind == "labour":
                check(
                    date.replace(day=1) == s.date, "Allocate within the salary month."
                )
            e.employee = s.employee
        if kind == "use":
            used = sum(D(x.details["quantity"]) for x in same)
            total = D(s.details["quantity"])
            check(
                used + d["quantity"] <= total, "Consumption exceeds available quantity."
            )
            e.amount = cash(s.amount * (used + d["quantity"]) / total) - allocated
            e.quote_line = s.quote_line
            if e.quote_line:
                check(
                    e.machine_id == e.quote_line.quotation.job_equipment_id,
                    "Use the quoted machine.",
                )
                meta["selling"] = str(cash(D(s.details["price"]) * d["quantity"]))
                meta["estimate"] = str(
                    cash(D(s.details["estimate_unit"]) * d["quantity"])
                )
    if kind == "purchase":
        e.amount = cash(d["quantity"] * d["unit_cost"] + (d["freight"] or ZERO))
        check(e.amount > ZERO, "Purchase cost rounds to zero.")
        if e.quote_line:
            check(e.quote_line.category == "part", "Choose a quoted part for an inventory purchase.")
            meta.update(
                price=str(e.quote_line.unit_price),
                estimate_unit=str(e.quote_line.internal_unit_cost),
            )
    if kind == "payroll":
        gross = sum(d[k] or ZERO for k in ("basic", "allowances", "overtime", "bonus"))
        e.amount = gross + (d["employer"] or ZERO)
        net = gross - (d["deductions"] or ZERO)
        check(net >= 0, "Deductions exceed gross wages.")
        meta["take_home"] = str(net)
    if kind == "earned":
        inv = w.Invoice.objects.select_for_update().get(pk=e.invoice_id)
        check(
            inv.status == "issued"
            and inv.region_id == region.pk
            and inv.currency == region.currency,
            "Check the issued invoice.",
        )
        check(date >= inv.issue_date, "Choose an earned date on or after issue.")
        check(inv.company_id == inv.job.company_id and inv.job.region_id == region.pk
              and inv.company.region_id == region.pk and inv.job.status != "cancelled",
              "Check invoice customer, job and region.")
        lines = list(inv.lines.select_for_update())
        available, pending = credit_balance(inv)
        check(not pending, "Review credit VAT under Monthly controls first.")
        prior = rows.filter(kind="earned", invoice=inv)
        if not (e.machine or e.contract or e.rental) and inv.job.job_type == "service":
            targets = {x.job_equipment_id for x in lines}
            if len(targets) == 1 and None not in targets:
                e.machine = lines[0].job_equipment
                meta["machine_id"] = e.machine_id
        if inv.job.job_type == "amc":
            check(e.machine, "Select the completed AMC job equipment.")
            card = approved_amc(e.machine)
            from zoneinfo import ZoneInfo
            check(date >= card.completed_at.astimezone(ZoneInfo(region.timezone)).date(),
                  "AMC income cannot precede completion.")
        else:
            check(not e.contract, "Choose an issued AMC job invoice for contract income.")
        if e.machine:
            check(inv.job_id == e.machine.job_id and e.machine.equipment.company_id == inv.company_id,
                  "Invoice equipment does not match.")
            if lines:
                limit = machine_limits(inv, lines).get(e.machine_id, ZERO)
                used_here = prior.filter(machine=e.machine).aggregate(s=Sum("amount"))["s"] or ZERO
                check(e.amount and used_here + e.amount <= limit,
                      "Check the selected machine and remaining invoice lines.")
        elif any(x.job_equipment_id or x.quotation_line_id for x in lines):
            check(False, "Allocate this invoice to the billed job equipment.")
        if e.contract:
            check(
                inv.company_id == e.contract.company_id,
                "Invoice customer does not match.",
            )
        if e.rental:
            check(
                inv.company_id == e.rental.order.company_id,
                "Invoice customer does not match.",
            )
            check(e.rental.confirmed_quantity and e.rental.confirmed_quantity > 0,
                  "Choose a confirmed rental line with units.")
            from zoneinfo import ZoneInfo
            reviewed = e.rental.order.reviewed_at
            check(reviewed and date >= reviewed.astimezone(ZoneInfo(region.timezone)).date(),
                  "Rental income cannot precede confirmation.")
            if e.amount is None:
                check(lines and not prior.exists() and all(x.category == "other" for x in lines),
                      "Use a dedicated rental invoice with Other lines and no prior allocations.")
                machine_limits(inv, lines)
                e.amount = available
                meta.update(amount=str(available), basis="Whole rental invoice", lines=[x.pk for x in lines])
        check(e.amount and e.amount > ZERO, "Enter a positive net amount.")
        used = prior.aggregate(s=Sum("amount"))["s"] or ZERO
        check(
            used + e.amount <= available,
            "Amount exceeds the remaining invoice value after tax and credits.",
        )
    check(e.amount > 0, "Enter a positive amount.")
    return e


def post(user, region, kind, form):
    stored = None
    try:
        with transaction.atomic():
            region = regions_for(user).select_for_update().get(pk=region.pk)
            bound = Posting(form.data, form.files, region=region, kind=kind)
            check(bound.is_valid(), "The source changed. Refresh and try again.")
            e = build(region, kind, bound.cleaned_data, user)
            from .controls import guard

            guard(region, e.date)
            if kind == "reverse":
                guard(region, e.source.date)
                from .models import Schedule

                check(
                    not Schedule.objects.filter(
                        template=e.source, stopped=None
                    ).exists(),
                    "Stop the monthly schedule before reversing.",
                )
            proof = bound.cleaned_data["evidence"]
            if proof:
                upload, e.digest, _, _ = proof
                check(
                    not Receipt.objects.filter(digest=e.digest).exists(),
                    "Already submitted as an expense receipt.",
                )
            e.full_clean()
            if proof:
                e.evidence.save(upload.name, upload, save=False)
                stored = e.evidence
            e.save(force_insert=True)
            return e
    except Exception:
        if stored:
            stored.storage.delete(stored.name)
        raise
