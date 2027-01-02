from calendar import monthrange
from datetime import timedelta
from decimal import Decimal
import hashlib, json
from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone
from django.core.exceptions import ValidationError
from web import models as w
from .models import (
    Alert,
    Entry,
    Expense,
    Schedule,
    Proposal,
    PeriodEvent,
    SalaryRevision,
    plate_key,
)
from .access import is_manager
from .forms import region_today
from .reporting import regions_for


def latest(region, date):
    return (
        PeriodEvent.objects.filter(region=region, month=date.replace(day=1))
        .order_by("-pk")
        .first()
    )


def guard(region, date):
    w.Region.objects.select_for_update().get(pk=region.pk)
    state = latest(region, date)
    if state and state.closed:
        raise ValidationError(
            "This month is closed. A global Manager must reopen it first."
        )


def notify(region, key, text, employee=None):
    people = (
        [employee.user]
        if employee
        else [
            p.user
            for p in w.EmployeeProfile.objects.filter(
                Q(region=region) | Q(global_scope=True)
            ).select_related("user")
            if is_manager(p.user)
        ]
    )
    for person in people:
        Alert.objects.get_or_create(
            recipient=person,
            key=key,
            defaults=dict(region=region, text=text[:450], manager=employee is None),
        )


def expense_notice(event):
    x = event.expense
    manager = event.action in ("submitted", "resubmitted", "cancelled")
    detail = " · Missing receipt" if manager and x.missing_receipt_reason else ""
    notify(
        x.region,
        f"claim-{event.pk}",
        f"{x} · {event.action}{detail}",
        None if manager else x.employee,
    )


def following(m):
    return (m.replace(day=28) + timedelta(days=4)).replace(day=1)


@transaction.atomic
def generate(region):
    from .posting import active

    r = w.Region.objects.select_for_update().get(pk=region.pk)
    month = region_today(r).replace(day=1)
    for s in Schedule.objects.filter(
        template__region=r, stopped=None, next_month__lte=month
    ):
        while s.next_month <= month:
            m = s.next_month
            state = latest(r, m)
            exists = (
                s.template.kind == "payroll"
                and Entry.objects.filter(
                    kind="payroll", employee=s.template.employee, date=m
                ).exists()
            )
            if (
                not exists
                and not (state and state.closed)
                and active(r).filter(pk=s.template_id).exists()
            ):
                p, _ = Proposal.objects.get_or_create(schedule=s, month=m)
                notify(
                    r,
                    f"draft-{p.pk}",
                    f"{s.template.reference} · {m:%b %Y} ready for review",
                )
            s.next_month = following(m)
        s.save(update_fields=["next_month"])


def pending(r):
    return Proposal.objects.filter(
        schedule__template__region=r, posted=None, skipped_by=None
    ).select_related("schedule__template")


@transaction.atomic
def change_period(user, r, m, closing, reason, *, exemptions=()):
    from .statements import statement

    r = regions_for(user).select_for_update().get(pk=r.pk)
    if (
        not reason.strip()
        or len(reason) > 300
        or m.day != 1
        or m >= region_today(r).replace(day=1)
    ):
        raise ValidationError("Choose a past month and provide a reason.")
    state = latest(r, m)
    if bool(state and state.closed) == closing:
        raise ValidationError("Month already in that state.")
    if not closing and not user.employee.global_scope:
        raise ValidationError("Only a global Manager may reopen a month.")
    data = {}
    if closing:
        generate(r)
        end = following(m) - timedelta(days=1)
        if (
            pending(r).filter(month=m).exists()
            or Expense.objects.filter(
                region=r,
                incurred_on__range=(m, end),
                status__in=["pending", "correction"],
            ).exists()
        ):
            raise ValidationError(
                "Resolve pending claims and recurring proposals first."
            )
        from .posting import active
        from .accuracy import reviewed_credits
        payroll = active(r).filter(kind="payroll", currency=r.currency, date=m)
        missing = set(w.EmployeeProfile.objects.filter(
            region=r, user__is_active=True
        ).exclude(pk__in=payroll.values("employee_id")).values_list("employee_id", flat=True))
        if set(exemptions) != missing:
            raise ValidationError("Record payroll or list exactly these exempt employees and explain why: "
                                  + (", ".join(sorted(missing)) or "none"))
        affected = active(r).filter(kind="earned", date__range=(m, end)).values("invoice_id")
        if reviewed_credits().filter(invoice__region=r, invoice__status="issued",
                invoice__tax_amount__gt=0, verified_tax=None).filter(
                Q(invoice_id__in=affected) | Q(invoice__issue_date__range=(m, end))).exists():
            raise ValidationError("Review credit VAT before closing this month.")
        data = json.loads(json.dumps(statement(user, r, m, end), default=str))
        if missing:
            data["warnings"].append("Payroll exemptions: " + ", ".join(sorted(missing)) + " — " + reason)
        data["title"] += " · Closed"
    ev = PeriodEvent.objects.create(
        region=r, month=m, closed=closing, actor=user, reason=reason, report=data
    )
    notify(r, f"period-{ev.pk}", f"{m:%B %Y} " + ("closed" if closing else "reopened"))
    return ev


@transaction.atomic
def correct_salary(user, original, form, reason, version):
    from .posting import active, build, check

    r = regions_for(user).select_for_update().get(pk=original.region_id)
    x = Entry.objects.select_for_update().get(pk=original.pk, region=r, kind="payroll")
    guard(r, x.date)
    check(
        x.currency == r.currency
        and version == SalaryRevision.objects.filter(salary=x).count(),
        "Salary changed. Reload before correcting.",
    )
    check(0 < len(reason.strip()) <= 300, "Enter a correction reason.")
    new = build(r, "payroll", form.cleaned_data, user)
    changes = active(r).filter(source=x)
    for kind, limit in [
        ("labour", new.amount),
        ("salary_paid", Decimal(new.details["take_home"])),
    ]:
        check(
            (changes.filter(kind=kind).aggregate(v=Sum("amount"))["v"] or 0) <= limit,
            "Correction below paid or allocated amount. Review linked records.",
        )
    before = dict(amount=str(x.amount), details=x.details)
    x.amount, x.details = new.amount, new.details
    x.full_clean()
    x.save(update_fields=["amount", "details"])
    rev = SalaryRevision.objects.create(
        salary=x,
        actor=user,
        reason=reason,
        before=before,
        after=dict(amount=str(x.amount), details=x.details),
    )
    notify(r, f"revision-{rev.pk}", f"{x.reference} · salary corrected")


def reminders(r):
    from .statements import statement

    generate(r)
    today = region_today(r)
    month = today.replace(day=1)
    for x in Expense.objects.filter(
        region=r, status="pending", created_at__lt=timezone.now() - timedelta(days=1)
    ):
        notify(r, f"awaiting-{x.pk}", f"{x} awaiting approval for over a day")
    for s in Schedule.objects.filter(
        template__region=r, stopped=None, next_month__lte=today + timedelta(days=7)
    ):
        notify(
            r,
            f"soon-{s.pk}-{s.next_month}",
            f"{s.template.reference} due for review on {s.next_month}",
        )
    manager = next(
        (
            p.user
            for p in w.EmployeeProfile.objects.filter(
                Q(region=r) | Q(global_scope=True)
            )
            if is_manager(p.user)
        ),
        None,
    )
    if manager:
        for warning in statement(manager, r, month, today)["warnings"]:
            key = hashlib.sha256(warning.encode()).hexdigest()
            notify(r, f"review-{r.pk}-{month}-{key}", warning)
    from .models import AlertPolicy

    limits = AlertPolicy.objects.filter(region=r).last()
    if limits:
        claims = Expense.objects.filter(
            region=r, currency=r.currency, incurred_on__range=(month, today)
        )
        if limits.claim_limit:
            for x in claims.filter(
                status__in=["pending", "approved"], amount__gt=limits.claim_limit
            ):
                notify(r, f"high-{x.pk}", f"{x} exceeds the claim review limit.")
        if limits.vehicle_limit:
            totals = {}
            for plate, value in (
                claims.filter(status="approved").exclude(vehicle_number="")
                .order_by().values_list("vehicle_number").annotate(total=Sum("amount"))
            ):
                key = plate_key(plate)
                totals[key] = totals.get(key, 0) + value
            for plate, value in totals.items():
                if value <= limits.vehicle_limit:
                    continue
                notify(
                    r,
                    f"fleet-{r.pk}-{month}-{plate}",
                    f"{plate} exceeds the monthly vehicle limit.",
                )
