"""Conservative service reconciliation. All writes go through the existing ledger rules."""
from datetime import datetime, time
from decimal import Decimal as D
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from web import models as w
from .controls import guard, notify
from .forms import region_today
from .models import Entry, Expense
from .posting import active, build, cash, ZERO
from .accuracy import approved_amc, credit_balance, machine_limits
from .reporting import regions_for


def require(ok, message):
    if not ok:
        raise ValidationError(message)


class Reconcile:
    def __init__(self, region, manager, since, hours, apply):
        self.region = region
        self.user = manager
        self.since = since
        self.hours = hours
        self.apply = apply
        self.today = region_today(region)
        self.zone = ZoneInfo(region.timezone)
        self.rows = active(region).filter(currency=region.currency)
        self.history = Entry.objects.filter(region=region)
        self.messages = []
        self.preview_labour = {}

    def day(self, instant):
        return instant.astimezone(self.zone).date()

    def review(self, label, reason):
        message = f"{label} · {reason}"
        self.messages.append("REVIEW " + message)
        if self.apply:
            key = sha256(message.encode()).hexdigest()[:32]
            notify(self.region, f"auto-{self.region.pk}-{key}", message)

    def attempt(self, label, fn, *args):
        try:
            with transaction.atomic():
                fn(*args)
        except ValidationError as error:
            self.review(label, " ".join(error.messages))

    def record(self, kind, ref, date, machine, description, trace, **fields):
        require(self.since <= date <= self.today, "Date outside automation period.")
        guard(self.region, date)
        require(not self.history.filter(reference=ref).exists(), "Reference already used or reversed.")
        entry = build(self.region, kind, dict(
            date=date, reference=ref, description="Automatic · " + description,
            machine=machine, token=uuid4(), **fields
        ), self.user, automated=True)
        trace["authorized_by"] = self.user.pk
        trace["source"] = "reconcile_service_finance"
        entry.details["automation"] = trace
        entry.full_clean()
        if self.apply:
            entry.save(force_insert=True)
        elif kind == "labour":
            # The database cannot see other proposed visits during a dry run.
            salary = entry.source
            if salary.pk not in self.preview_labour:
                self.preview_labour[salary.pk] = salary.amount - sum(
                    self.rows.filter(source=salary, kind="labour").values_list("amount", flat=True)
                )
            require(entry.amount <= self.preview_labour[salary.pk], "Payroll balance exceeded.")
            self.preview_labour[salary.pk] -= entry.amount
        self.messages.append(
            f"{'POSTED' if self.apply else 'PREVIEW'} {ref} {date} "
            f"{machine.reference} {self.region.currency} {entry.amount} · {description}"
        )

    def revenue(self, invoice, lines, confirmed):
        ceiling, pending = credit_balance(invoice)
        rentals = self.rows.filter(invoice=invoice, kind="earned", rental__isnull=False)
        if rentals.exists() and not pending and sum(x.amount for x in rentals) == ceiling:
            self.messages.append(f"KEEP {invoice.number} · rental already allocated")
            return
        require(not pending, "Confirm credit VAT in Monthly controls.")
        limits = machine_limits(invoice, lines)
        require(None not in limits and limits, "Check missing equipment or allocate rental manually.")
        require(ceiling > ZERO, "No positive amount available.")
        require(len(limits) == 1 or ceiling == sum(limits.values()),
                "Allocate mixed-machine credits manually.")
        plan = {}
        for key, limit in limits.items():
            require(key in confirmed, "Awaiting eligible completed work or manual allocation.")
            machine, doc, date = confirmed[key]
            for x in lines:
                if x.job_equipment_id != key:
                    continue
                if isinstance(doc, w.InspectionReport):
                    require(x.category == "service" and not x.quotation_line_id,
                            "Check inspection-only invoice charges.")
                if x.quotation_line_id:
                    quote = x.quotation_line.quotation
                    require(quote.job_equipment_id == key and quote.status == "approved"
                            and quote.region_id == self.region.pk and quote.currency == invoice.currency,
                            "Check quotation links.")
            amount = min(limit, ceiling)
            if amount:
                plan[key] = (amount, machine, doc, max(invoice.issue_date, date))
        prior = self.rows.filter(kind="earned", invoice=invoice)
        if self.history.filter(kind="earned", invoice=invoice).exists():
            require(prior.count() == len(plan) and all(
                e.machine_id in plan and e.amount == plan[e.machine_id][0]
                and e.date == plan[e.machine_id][3] for e in prior
            ) and len({e.machine_id for e in prior}) == len(plan),
                "Existing allocation, credit or reversal. Check allocation history.")
            self.messages.append(f"KEEP {invoice.number} · already allocated {ceiling}")
            return
        for key, (amount, machine, doc, date) in plan.items():
            ref = f"AUTO-INV-{invoice.pk}" + (f"-{key}" if len(limits) > 1 else "")
            label = "AMC" if machine.job.job_type == "amc" else "Service"
            self.record("earned", ref, date, machine, f"{label} revenue {invoice.number}",
                        dict(document=doc._meta.model_name, document_id=doc.pk, version=doc.version,
                             invoice=invoice.pk, ceiling=str(ceiling)), invoice=invoice, amount=amount)

    def material(self, item, machine, date):
        q = item.source_line
        require(q and q.quotation.job_equipment_id == machine.pk and
                q.quotation.region_id == self.region.pk and q.quotation.currency == self.region.currency
                and q.quotation.status == "approved" and not hasattr(q.quotation, "next_version"),
                "Missing or outdated approved quotation line.")
        require(item.quantity_used > 0, "Confirm quantity used.")
        require(item.card.work_items.filter(source_line=q).count() == 1,
                "Repeated part on card. Verify the combined quantity manually.")
        previous = self.history.filter(kind="use", quote_line=q)
        if previous.exists():
            used = self.rows.filter(kind="use", quote_line=q, machine=machine)
            if used.exists() and sum(D(x.details["quantity"]) for x in used) == item.quantity_used:
                self.messages.append(f"KEEP part {q.pk} · consumption already recorded")
                return
            raise ValidationError("Check previous or reversed consumption.")
        require(not self.rows.filter(kind="use", machine=machine, quote_line=None).exists(),
                "Check unlinked material consumption first.")
        require(not Expense.objects.filter(region=self.region, job_equipment=machine,
                    category__in=["purchase", "tools"], status__in=["approved", "pending", "correction"]).exists(),
                "Check possible overlap with employee purchases.")
        purchases = list(self.rows.filter(kind="purchase", quote_line=q)[:2])
        require(len(purchases) == 1, "Link exactly one actual purchase or allocate manually.")
        purchase = purchases[0]
        require(all(k in purchase.details for k in ("quantity", "price", "estimate_unit")),
                "Purchase details incomplete.")
        self.record("use", f"AUTO-PART-{q.pk}", date, machine,
                    f"Consumed part {q.pk} from {purchase.reference}",
                    dict(card=item.card_id, item=item.pk, quantity=str(item.quantity_used)),
                    source=purchase, quantity=item.quantity_used)

    def labour(self, visit, machine):
        a, b, employee = visit.actual_arrival, visit.actual_end, visit.technician
        require(employee and employee.region_id == self.region.pk and a and b and a < b <= timezone.now(),
                "Check technician, arrival and departure.")
        date = self.day(b)
        month = date.replace(day=1)
        require(self.day(a).replace(day=1) == month, "Split cross-month attendance manually.")
        require(not w.ServiceAppointment.objects.filter(
            technician=employee, actual_arrival__lt=b
        ).filter(Q(actual_end__gt=a) | Q(actual_end=None)).exclude(pk=visit.pk).exists(),
            "Overlapping attendance. Check visit times.")
        salary = self.rows.filter(kind="payroll", employee=employee, date=month).first()
        require(salary, f"Confirm payroll for {employee.employee_id} in {month:%Y-%m}.")
        require(self.hours, "Monthly working hours not configured. Allocate labour manually.")
        seconds = D(str((b-a).total_seconds()))
        amount = cash(salary.amount * seconds / (self.hours * 3600))
        ref = f"AUTO-VISIT-{visit.pk}"
        existing = self.rows.filter(reference=ref).first()
        if existing:
            require(existing.kind == "labour" and existing.amount == amount and
                    existing.source_id == salary.pk and existing.machine_id == machine.pk
                    and existing.date == date and existing.details.get("automation", {}).get("visit") == visit.pk,
                    "Attendance or payroll changed. Review prior allocation.")
            self.messages.append("KEEP " + ref)
            return
        prior = self.history.filter(kind="labour", source=salary, machine=machine)
        require(all(x.details.get("automation", {}).get("visit") for x in prior),
                "Existing manual labour allocation. Review before adding more.")
        self.record("labour", ref, date, machine, f"Attendance for visit {visit.pk}",
                    dict(visit=visit.pk, seconds=str(seconds), monthly_hours=str(self.hours),
                         payroll_amount=str(salary.amount)), source=salary, amount=amount)

    def machine(self, machine):
        if machine.job.job_type == "amc":
            approved_amc(machine)
        else:
            require(not machine.amc_coverage_id, "Check unexpected AMC coverage.")
        require(machine.equipment.company_id == machine.job.company_id, "Check equipment ownership.")
        card = w.JobCompletionCard.objects.select_for_update().filter(
            job_equipment=machine).order_by("-version").first()
        if card:
            doc = card
            completed = card.completed_at
        else:
            doc = w.InspectionReport.objects.select_for_update().filter(
                job_equipment=machine, purpose="customer").order_by("-version").first()
            require(doc and machine.appointments.filter(purpose="inspection", status="completed").exists()
                    and not machine.appointments.exclude(purpose="inspection").exclude(
                        status__in=["cancelled", "missed"]).exists()
                    and not machine.quotations.filter(status="approved").exists(),
                    "Check completion card or inspection-only work.")
            completed = doc.inspected_at
        require(doc.status == "approved" and completed <= timezone.now(),
                "Latest document must be approved and work completed.")
        require(doc.technician.region_id == self.region.pk, "Check technician region.")
        require(doc.version == 1, "Revised document. Check previous costs and revenue manually.")
        date = self.day(completed)
        if date < self.since:
            # A new invoice can relate to earlier approved work. Do not backfill its costs.
            return doc, date
        if card:
            for item in card.work_items.select_related("source_line__quotation"):
                if item.source_line_id and item.source_line.category != "part":
                    continue
                if item.source_line_id or item.quantity_used:
                    self.attempt(f"{machine.reference} work item {item.pk}", self.material, item, machine, date)
        visits = list(machine.appointments.select_for_update().filter(status="completed"))
        if not visits:
            self.review(machine.reference, "No completed attendance. Review labour.")
        for visit in visits:
            self.attempt(f"{machine.reference} visit {visit.pk}", self.labour, visit, machine)
        return doc, date

    def job(self, job):
        confirmed = {}
        machines = w.JobEquipment.objects.select_for_update().filter(job=job)
        for machine in machines:
            if machine.status == "completed":
                try:
                    result = self.machine(machine)
                    if result:
                        confirmed[machine.pk] = (machine, *result)
                except ValidationError as error:
                    self.review(machine.reference, " ".join(error.messages))
        invoices = w.Invoice.objects.select_for_update().filter(
            job=job, region=self.region, company=job.company, currency=self.region.currency,
            status="issued", issue_date__gte=self.since, issue_date__lte=self.today)
        for inv in invoices:
            lines = list(inv.lines.select_for_update())
            mark = len(self.messages)
            try:
                with transaction.atomic():
                    self.revenue(inv, lines, confirmed)
            except ValidationError as exc:
                # The whole invoice rolled back, including any earlier machine lines.
                del self.messages[mark:]
                self.review(inv.number, " ".join(exc.messages))


@transaction.atomic
def reconcile(user, region_id, since, hours=None, apply=False, job_id=None):
    region = regions_for(user).select_for_update().get(pk=region_id, is_active=True)
    require(since <= region_today(region), "Choose today or an earlier start date.")
    if hours is not None:
        hours = D(str(hours))
        require(hours.is_finite() and D("0.01") <= hours <= 744, "Invalid monthly hours.")
    runner = Reconcile(region, user, since, hours, apply)
    jobs = w.ServiceJob.objects.filter(region=region, company__region=region, job_type__in=["service", "amc"],
            is_historical_import=False).exclude(status="cancelled")
    if job_id is not None:
        jobs = jobs.filter(pk=job_id)
    else:
        # Limit long-running workers to jobs with relevant documents or new bills.
        cutoff = datetime.combine(since, time.min, tzinfo=runner.zone)
        recent = w.JobEquipment.objects.filter(job__region=region).filter(
            Q(jobcompletioncard_versions__completed_at__gte=cutoff) |
            Q(inspectionreport_versions__inspected_at__gte=cutoff)
        ).values("job_id")
        billed = w.Invoice.objects.filter(region=region, issue_date__gte=since,
                                          status="issued").values("job_id")
        jobs = jobs.filter(Q(pk__in=recent) | Q(pk__in=billed))
    for job in jobs.select_for_update().order_by("pk"):
        runner.job(job)
    return runner.messages
