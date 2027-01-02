from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from .access import manager_expenses, require_submit
from .forms import ClaimForm, region_today
from .models import CashReimbursementSequence, Expense, ExpenseEvent, Receipt, Reimbursement

ZERO = Decimal("0.00")


def snapshot(expense):
    receipt = expense.receipts.filter(current=True).values_list("pk", flat=True).first()
    return {
        "status": expense.status,
        "category": expense.category,
        "amount": str(expense.amount),
        "currency": expense.currency,
        "incurred_on": str(expense.incurred_on),
        "description": expense.description,
        "employee": expense.employee_id,
        "region": expense.region_id,
        "vehicle_number": expense.vehicle_number,
        "workshop": {
            k: str(getattr(expense, k)) for k in ("parts_cost", "labour_cost", "other_cost")
        } if expense.itemized else None,
        "litres": str(expense.litres) if expense.litres is not None else None,
        "odometer": expense.odometer,
        "vendor": expense.vendor,
        "breakdown": expense.breakdown,
        "job_equipment": expense.job_equipment_id,
        "funding": expense.funding,
        "payment_method": expense.payment_method,
        "reference": expense.reference,
        "missing_receipt_reason": expense.missing_receipt_reason,
        "receipts": list(
            expense.receipts.filter(current=True).values_list("pk", flat=True)
        ),
        "receipt": receipt,
        "review_reason": expense.review_reason,
    }


def event(expense, user, action, reason=""):
    item = ExpenseEvent.objects.create(
        expense=expense,
        actor=user,
        action=action,
        reason=reason,
        snapshot=snapshot(expense),
    )
    from .controls import expense_notice

    expense_notice(item)


def persist_claim(user, form, pk=None):
    employee = require_submit(user)
    written = []
    try:
        with transaction.atomic():
            if pk:
                locked = Expense.objects.select_for_update().get(
                    pk=pk, employee=employee
                )
                if (
                    locked.status != Expense.Status.CORRECTION
                    or locked.region_id != employee.region_id
                ):
                    raise ValidationError(
                        "Only an expense returned for correction in your current region can be resubmitted."
                    )
                # Rebind and validate against the locked record to prevent stale edits.
                checked = ClaimForm(
                    form.data,
                    form.files,
                    user=user,
                    instance=locked,
                    existing_receipt=locked.receipts.filter(current=True).exists(),
                )
                if not checked.is_valid():
                    raise ValidationError(
                        "The correction is no longer valid. Reload the record."
                    )
                form = checked
            else:
                existing = Expense.objects.filter(
                    submission_token=form.cleaned_data["token"], employee=employee
                ).first()
                if existing:
                    return existing
            expense = form.save(commit=False)
            if pk is None:
                expense.employee = employee
                expense.region = employee.region
                expense.currency = employee.region.currency
                expense.submission_token = form.cleaned_data["token"]
            expense.status = Expense.Status.PENDING
            expense.review_reason = ""
            expense.reviewed_by = None
            expense.reviewed_at = None
            from .models import Entry
            from web.models import Region

            Region.objects.select_for_update().get(pk=employee.region_id)
            from .controls import guard

            guard(employee.region, expense.incurred_on)
            if expense.vehicle_id:
                from .models import Vehicle

                if (
                    not Vehicle.objects.select_for_update()
                    .filter(
                        pk=expense.vehicle_id,
                        state="active",
                        employee=employee,
                        region=employee.region,
                        plate=expense.vehicle_number,
                    )
                    .exists()
                ):
                    raise ValidationError(
                        "Vehicle assignment changed. Reload the form."
                    )
            expense.full_clean()
            expense.save()
            uploads = form.cleaned_data.get("receipt")
            if uploads:
                expense.receipts.filter(current=True).update(current=False)
            for upload, digest, content_type, original in uploads:
                if Entry.objects.filter(digest=digest).exists():
                    raise ValidationError(
                        "This file is already recorded. Check with your Manager."
                    )
                already = Receipt.objects.filter(digest=digest).first()
                if already:
                    if already.expense_id != expense.pk or already.current:
                        raise ValidationError(
                            "This receipt cannot be used for another claim. Check the receipt or contact your Manager."
                        )
                    Receipt.objects.filter(pk=already.pk).update(current=True)
                else:
                    attachment = Receipt(
                        expense=expense,
                        digest=digest,
                        content_type=content_type,
                        original_name=original,
                    )
                    attachment.file.save(upload.name, upload, save=False)
                    written.append((attachment.file.storage, attachment.file.name))
                    attachment.save(force_insert=True)
            event(expense, user, "resubmitted" if pk else "submitted")
            return expense
    except IntegrityError:
        for storage, name in written:
            storage.delete(name)
        raise ValidationError(
            "This submission could not be saved. Check for a repeated receipt or submission and reload."
        )
    except Exception:
        for storage, name in written:
            storage.delete(name)
        raise


@transaction.atomic
def review_claim(user, pk, decision, reason):
    expense = manager_expenses(user).select_for_update().get(pk=pk)
    from .controls import guard

    guard(expense.region, expense.incurred_on)
    if expense.status != Expense.Status.PENDING:
        raise ValidationError("Only a pending claim can be reviewed.")
    if expense.employee.user_id == user.pk:
        raise ValidationError(
            "Ask another authorized Manager to review your own claim."
        )
    if decision not in (
        Expense.Status.APPROVED,
        Expense.Status.REJECTED,
        Expense.Status.CORRECTION,
    ):
        raise ValidationError("Invalid decision.")
    if decision != Expense.Status.APPROVED and not reason.strip():
        raise ValidationError("Explain the decision.")
    if (
        decision == Expense.Status.APPROVED
        and not expense.receipts.filter(current=True).exists()
        and not reason.strip()
    ):
        raise ValidationError(
            "Explain why you approve a claim without receipt evidence."
        )
    expense.status = decision
    expense.reviewed_by = user
    expense.reviewed_at = timezone.now()
    expense.review_reason = reason
    expense.full_clean()
    expense.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
            "review_reason",
            "updated_at",
        ]
    )
    event(expense, user, decision, reason)
    return expense


@transaction.atomic
def cancel_claim(user, pk):
    employee = require_submit(user)
    expense = Expense.objects.select_for_update().get(pk=pk, employee=employee)
    if expense.status not in (Expense.Status.PENDING, Expense.Status.CORRECTION):
        raise ValidationError("Only a pending or returned claim can be cancelled.")
    expense.status = Expense.Status.CANCELLED
    expense.reviewed_by = user
    expense.reviewed_at = timezone.now()
    expense.review_reason = "Cancelled by employee."
    expense.full_clean()
    expense.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
            "review_reason",
            "updated_at",
        ]
    )
    event(expense, user, "cancelled", expense.review_reason)
    return expense


def reimbursed(expense):
    return expense.reimbursements.aggregate(total=Sum("amount"))["total"] or ZERO


def reimbursement_status(expense, paid):
    if expense.funding == Expense.Funding.COMPANY:
        return "Not required"
    if expense.status != Expense.Status.APPROVED:
        return "Not yet eligible"
    if paid == expense.amount:
        return "Reimbursed"
    return "Partially reimbursed" if paid else "Awaiting reimbursement"


def next_cash_reference(region, paid_on):
    # Called only after guard() has locked the region inside record_reimbursement.
    # The DB unique constraints and row lock also protect against concurrent Managers.
    sequence, _ = CashReimbursementSequence.objects.select_for_update().get_or_create(
        region=region, year=paid_on.year
    )
    number = sequence.next_number
    while True:
        reference = f"{region.code}-CASH-{paid_on.year}-{number:06d}"
        number += 1
        # Historical manual references may already use this format; never reuse them.
        if not Reimbursement.objects.filter(reference=reference).exists():
            break
    sequence.next_number = number
    sequence.save(update_fields=["next_number"])
    return reference


@transaction.atomic
def record_reimbursement(user, pk, data):
    expense = manager_expenses(user).select_for_update().get(pk=pk)
    from .controls import guard

    if expense.employee.user_id == user.pk:
        raise ValidationError("Another manager must record your reimbursement.")
    guard(expense.region, data["paid_on"])
    existing = Reimbursement.objects.filter(
        token=data["token"], expense=expense
    ).first()
    if existing:
        return existing
    method = data.get("payment_method")
    allowed_methods = (
        Reimbursement.Method.CASH, Reimbursement.Method.BANK, Reimbursement.Method.CHEQUE,
    )
    if method not in allowed_methods:
        raise ValidationError("Select a valid reimbursement payment method.")
    reference = (data.get("reference") or "").strip()
    if method != Reimbursement.Method.CASH and not reference:
        raise ValidationError("Enter the bank transaction reference or cheque number.")
    if (
        expense.status != Expense.Status.APPROVED
        or expense.funding != Expense.Funding.PERSONAL
    ):
        raise ValidationError("Only approved personally paid claims are eligible.")
    if data["paid_on"] < expense.incurred_on or data["paid_on"] > region_today(
        expense.region
    ):
        raise ValidationError(
            "Reimbursement date must be between the expense date and today."
        )
    if data["amount"] > expense.amount - reimbursed(expense):
        raise ValidationError("Reimbursement exceeds the remaining amount.")
    if method == Reimbursement.Method.CASH:
        reference = next_cash_reference(expense.region, data["paid_on"])
    elif expense.reimbursements.filter(reference__iexact=reference).exists():
        raise ValidationError(
            "This payment reference is already recorded for the claim."
        )
    entry = Reimbursement(
        expense=expense,
        amount=data["amount"],
        paid_on=data["paid_on"],
        payment_method=method,
        reference=reference,
        recorded_by=user,
        token=data["token"],
    )
    entry.full_clean()
    entry.save()
    event(
        expense,
        user,
        "reimbursement",
        f"{entry.amount} {expense.currency}; {entry.get_payment_method_display()}; {entry.reference}",
    )
    return entry
