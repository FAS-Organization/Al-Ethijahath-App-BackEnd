from datetime import date
from urllib.parse import urlencode
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Count, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods
from . import access, services
from .forms import ClaimForm, ReviewForm, ReimbursementForm, region_today
from .models import Expense, Receipt, Reimbursement, ExpenseCategory, plate_key
from web.models import Region
from .reporting import overview_rows, overview_records, OVERVIEW_SECTIONS, regions_for
from .statements import overview_profit_rows


def page(request, template, title, **context):
    from .panel import alerts

    context["unread_finance"] = alerts(request.user).filter(read=False).count()
    return render(
        request,
        "finance/" + template,
        {
            **admin.site.each_context(request),
            "is_nav_sidebar_enabled": False,
            "title": title,
            "finance_manager": access.is_manager(request.user),
            "finance_submit": access.can_submit(request.user),
            **context,
        },
    )


class OverviewFilter(forms.Form):
    start = forms.DateField(widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    end = forms.DateField(widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    region = forms.ModelChoiceField(
        queryset=Region.objects.none(),
        required=False,
        empty_label="All permitted regions",
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["region"].queryset = regions_for(user)

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end"):
            if data["end"] < data["start"]:
                self.add_error("end", "End date must be on or after start date.")
            elif data["end"] == date.max or (data["end"] - data["start"]).days > 3660:
                self.add_error("end", "Select a reporting period of at most ten years.")
        return data


@require_GET
def overview(request):
    access.require_manager(request.user)
    today = timezone.localdate()
    data = request.GET.copy()
    if "start" not in data:
        data["start"] = today.replace(day=1).isoformat()
    if "end" not in data:
        data["end"] = today.isoformat()
    form = OverviewFilter(data, user=request.user)
    section = request.GET.get("section", "billing")
    if section not in dict(OVERVIEW_SECTIONS):
        section = "billing"
    rows = []
    profit_rows = []
    profit_query = ""
    records = None
    filter_query = ""
    region_label = ""
    period_start = period_end = None
    if form.is_valid():
        selected = form.cleaned_data["region"]
        region_id = selected.pk if selected else None
        period_start, period_end = form.cleaned_data["start"], form.cleaned_data["end"]
        rows = overview_rows(request.user, period_start, period_end, region_id)
        profit_rows = overview_profit_rows(
            request.user, period_start, period_end, region_id
        )
        # Detailed P&L accepts a shorter date range than the overview.
        if period_end.year < 9999 and (period_end - period_start).days <= 731:
            profit_query = urlencode({
                "start": period_start.isoformat(), "end": period_end.isoformat(),
            })
        records = overview_records(
            request.user, period_start, period_end, region_id, section,
            request.GET.get("page", 1),
        )
        filter_query = urlencode({
            "start": period_start.isoformat(), "end": period_end.isoformat(),
            "region": region_id or "",
        })
        region_label = selected.name if selected else (
            "All permitted regions" if request.user.employee.global_scope
            else request.user.employee.region.name
        )
    count = (
        access.manager_expenses(request.user)
        .filter(status=Expense.Status.PENDING)
        .count()
    )
    return page(
        request,
        "overview.html",
        "Financial management",
        form=form,
        rows=rows,
        profit_rows=profit_rows,
        profit_query=profit_query,
        pending_count=count,
        section=section,
        sections=OVERVIEW_SECTIONS,
        records=records,
        period_start=period_start,
        period_end=period_end,
        region_label=region_label,
        filter_query=filter_query,
    )


def list_expenses(request, rows, title, manager=False):
    state = request.GET.get("status", Expense.Status.PENDING if manager else "")
    category = request.GET.get("category", "")
    if category in ExpenseCategory.values:
        rows = rows.filter(category=category)
    query = request.GET.get("q", "").strip()[:100]
    if query:
        rows = rows.filter(
            Q(employee__employee_id__icontains=query) | Q(description__icontains=query)
            | Q(vehicle_number__icontains=plate_key(query)) | Q(vendor__icontains=query)
            | Q(reference__icontains=query)
        )
    if state in Expense.Status.values:
        rows = rows.filter(status=state)
    elif state:
        state = ""
    rows = rows.select_related(
        "employee__user", "region", "subcategory", "vehicle",
        "job_equipment__job__company", "job_equipment__job__site",
    ).annotate(
        current_receipt_count=Count("receipts", filter=Q(receipts__current=True))
    ).order_by("-created_at", "-pk")
    pagination = Paginator(rows, 25).get_page(request.GET.get("page"))
    claims = list(pagination.object_list)
    from django.db.models import Sum
    payments = dict(
        Reimbursement.objects.filter(expense__in=claims)
        .order_by().values_list("expense_id").annotate(total=Sum("amount"))
    )
    for claim in claims:
        if claim.funding == Expense.Funding.PERSONAL and claim.status == Expense.Status.APPROVED:
            claim.outstanding = claim.amount - payments.get(claim.pk, 0)
    pagination.object_list = claims
    return page(
        request,
        "list.html",
        title,
        pagination=pagination,
        states=Expense.Status.choices,
        categories=ExpenseCategory.choices, category=category, query=query,
        selected=state,
        queue=manager,
    )


@require_GET
def my_expenses(request):
    return list_expenses(request, access.own_expenses(request.user), "My expenses")


@require_GET
def approvals(request):
    return list_expenses(
        request, access.manager_expenses(request.user), "Expense approvals", True
    )


@require_http_methods(["GET", "POST"])
def new_expense(request):
    access.require_submit(request.user)
    form = ClaimForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            expense = services.persist_claim(request.user, form)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, "Expense submitted for Manager review.")
            return redirect("finance:detail", pk=expense.pk)
    return page(
        request,
        "form.html",
        "Submit expense",
        form=form,
        currency=request.user.employee.region.currency,
    )


@require_http_methods(["GET", "POST"])
def correct(request, pk):
    expense = get_object_or_404(access.own_expenses(request.user), pk=pk)
    if (
        expense.status != Expense.Status.CORRECTION
        or expense.region_id != request.user.employee.region_id
    ):
        raise PermissionDenied()
    form = ClaimForm(
        request.POST or None,
        request.FILES or None,
        user=request.user,
        instance=expense,
        existing_receipt=expense.receipts.filter(current=True).exists(),
    )
    if request.method == "POST" and form.is_valid():
        try:
            services.persist_claim(request.user, form, pk)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        except Expense.DoesNotExist:
            raise Http404
        else:
            messages.success(request, "Corrected expense resubmitted.")
            return redirect("finance:detail", pk=pk)
    return page(
        request,
        "form.html",
        "Correct expense",
        form=form,
        currency=expense.currency,
        correction=expense.review_reason,
    )


def visible_expense(request, pk):
    if access.is_manager(request.user):
        obj = access.manager_expenses(request.user).filter(pk=pk).first()
        if obj:
            return obj
    if access.can_submit(request.user):
        return get_object_or_404(access.own_expenses(request.user), pk=pk)
    if access.is_manager(request.user):
        raise Http404
    raise PermissionDenied()


@require_http_methods(["GET", "POST"])
def detail(request, pk):
    expense = visible_expense(request, pk)
    manager = (
        access.is_manager(request.user)
        and access.manager_expenses(request.user).filter(pk=pk).exists()
    )
    owner = (
        access.can_submit(request.user)
        and expense.employee_id == request.user.employee.pk
    )
    review = ReviewForm()
    reimburse = ReimbursementForm(initial={"paid_on": region_today(expense.region)})
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "review" and manager:
                review = ReviewForm(request.POST)
                if review.is_valid():
                    services.review_claim(request.user, pk, **review.cleaned_data)
                    messages.success(request, "Review recorded.")
                    return redirect("finance:detail", pk=pk)
            elif action == "reimburse" and manager:
                reimburse = ReimbursementForm(request.POST)
                if reimburse.is_valid():
                    services.record_reimbursement(
                        request.user, pk, reimburse.cleaned_data
                    )
                    messages.success(
                        request, "Reimbursement recorded. See the payment reference in reimbursement history. No new expense was created."
                    )
                    return redirect("finance:detail", pk=pk)
            elif action == "cancel" and owner:
                services.cancel_claim(request.user, pk)
                messages.success(request, "Expense cancelled.")
                return redirect("finance:detail", pk=pk)
            else:
                raise PermissionDenied()
        except (ValidationError, IntegrityError) as exc:
            messages.error(
                request,
                (
                    "; ".join(exc.messages)
                    if isinstance(exc, ValidationError)
                    else "This operation could not be recorded. Reload the claim and check payment references."
                ),
            )
        except Expense.DoesNotExist:
            raise Http404
        expense.refresh_from_db()
    paid = services.reimbursed(expense)
    may_review = (
        manager
        and expense.status == Expense.Status.PENDING
        and expense.employee.user_id != request.user.pk
    )
    may_reimburse = (
        manager
        and expense.employee.user_id != request.user.pk
        and expense.status == Expense.Status.APPROVED
        and expense.funding == Expense.Funding.PERSONAL
        and paid < expense.amount
    )
    if may_reimburse and not reimburse.is_bound:
        reimburse.initial["amount"] = expense.amount - paid
    similar = []
    if may_review:
        match = Q(incurred_on=expense.incurred_on, category=expense.category, amount=expense.amount)
        if expense.reference.strip():
            match |= Q(reference__iexact=expense.reference)
        similar = access.manager_expenses(request.user).filter(
            match, employee_id=expense.employee_id, region_id=expense.region_id,
            currency=expense.currency,
        ).exclude(pk=pk).exclude(status__in=["cancelled", "rejected"])[:5]
    return page(
        request,
        "detail.html",
        str(expense),
        expense=expense,
        review=review,
        reimburse=reimburse,
        paid=paid,
        remaining_reimbursement=expense.amount - paid if (
            expense.funding == Expense.Funding.PERSONAL
            and expense.status == Expense.Status.APPROVED
        ) else None,
        reimbursement_status=services.reimbursement_status(expense, paid),
        may_review=may_review,
        similar=similar,
        may_reimburse=may_reimburse,
        may_correct=owner
        and expense.status == Expense.Status.CORRECTION
        and expense.region_id == request.user.employee.region_id,
        may_cancel=owner
        and expense.status in (Expense.Status.PENDING, Expense.Status.CORRECTION),
        history=expense.events.select_related("actor"),
        receipts=expense.receipts.order_by("-created_at"),
        payments=expense.reimbursements.all(),
    )



class ReimbursementFilter(forms.Form):
    employee = forms.CharField(required=False, max_length=150, label="Employee ID or name")
    reference = forms.CharField(required=False, max_length=100, label="Payment reference")
    start = forms.DateField(required=False, label="Paid from", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    end = forms.DateField(required=False, label="Paid to", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    method = forms.ChoiceField(
        required=False, choices=[("", "All payment methods")] + list(Reimbursement.Method.choices),
        label="Payment method",
    )

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            self.add_error("end", "End date must be on or after start date.")
        return data


@require_GET
def reimbursements(request):
    # Scope records before applying any search terms. This never exposes another
    # region's data to a regional Manager or gives expense submitters finance access.
    expenses = access.manager_expenses(request.user)
    rows = Reimbursement.objects.filter(expense__in=expenses).select_related(
        "expense__employee__user", "expense__region", "recorded_by"
    ).order_by("-paid_on", "-pk")
    form = ReimbursementFilter(request.GET)
    if form.is_valid():
        data = form.cleaned_data
        if data["employee"]:
            employee = data["employee"]
            rows = rows.filter(
                Q(expense__employee__employee_id__icontains=employee)
                | Q(expense__employee__user__first_name__icontains=employee)
                | Q(expense__employee__user__last_name__icontains=employee)
                | Q(expense__employee__user__email__icontains=employee)
            )
        if data["reference"]:
            rows = rows.filter(reference__icontains=data["reference"])
        if data["start"]:
            rows = rows.filter(paid_on__gte=data["start"])
        if data["end"]:
            rows = rows.filter(paid_on__lte=data["end"])
        if data["method"]:
            rows = rows.filter(payment_method=data["method"])
    else:
        rows = rows.none()
    pagination = Paginator(rows, 25).get_page(request.GET.get("page"))
    filters = request.GET.copy()
    filters.pop("page", None)
    return page(
        request, "reimbursements.html", "Reimbursements",
        form=form, pagination=pagination, filter_query=filters.urlencode(),
    )

@require_GET
def receipt(request, pk, receipt_id):
    expense = visible_expense(request, pk)
    item = get_object_or_404(Receipt, expense=expense, pk=receipt_id)
    try:
        response = FileResponse(
            item.file.open("rb"),
            content_type=item.content_type,
            as_attachment=item.content_type == "application/pdf"
            or request.GET.get("download") == "1",
            filename=item.original_name,
        )
    except (OSError, ValueError):
        raise Http404
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
