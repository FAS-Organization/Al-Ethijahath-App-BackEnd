import json
from calendar import monthrange

from django.core.paginator import Paginator
from django import forms
from django.db import transaction, IntegrityError
from django.db.models import Exists, OuterRef
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect
from django.contrib import messages
from django.views.decorators.http import require_http_methods, require_GET


from web import models as w
from . import access
from .models import (
    Vehicle,
    VehicleHistory,
    Category,
    Entry,
    ReviewSnapshot,
    KINDS,
    ExpenseEvent,
    Expense, plate_key,
)
from .views import page
from .posting import Posting, post, region_today, day, active
from .reporting import regions_for
from .statements import statement
from .exports import export
from .dashboard import dashboard, periods


def scope(request, region_id):
    return get_object_or_404(regions_for(request.user), pk=region_id)


class Range(forms.Form):
    start = day()
    end = day()

    def clean(self):
        d = super().clean()
        if not self.errors and (
            d["end"].year >= 9999 or not 0 <= (d["end"] - d["start"]).days <= 731
        ):
            raise ValidationError("Choose an ordered range of up to two years.")
        return d


@require_GET
def desk(request):
    regions = regions_for(request.user)
    return page(request, "desk.html", "Finance workspace", regions=regions)


@require_http_methods(["GET", "POST"])
def report(request, region_id):
    r = scope(request, region_id)
    today = region_today(r)
    form = Range(
        request.GET
        if "start" in request.GET or "end" in request.GET
        else {"start": today.replace(day=1), "end": today}
    )
    data = None
    if form.is_valid():
        a, b = form.cleaned_data["start"], form.cleaned_data["end"]
        data = statement(request.user, r, a, b)
        if request.method == "POST":
            reason = request.POST.get("reason", "").strip()
            if (
                a.day != 1
                or a.replace(day=monthrange(a.year, a.month)[1]) != b
                or b >= today
                or not 1 <= len(reason) <= 300
            ):
                form.add_error(
                    None, "Select a whole past month and enter a review note."
                )
            else:
                snap, created = ReviewSnapshot.objects.get_or_create(
                    region=r,
                    currency=r.currency,
                    month=a,
                    defaults=dict(
                        actor=request.user,
                        reason=reason,
                        report=json.loads(json.dumps(data, default=str)),
                    ),
                )
                if not created:
                    messages.warning(
                        request,
                        "Showing the original snapshot. It was not overwritten.",
                    )
                return redirect("finance:snapshot", pk=snap.pk)
        if request.GET.get("format"):
            return export(data, request.GET["format"])
    entries = (
        Entry.objects.filter(region=r)
        .select_related("schedule")
        .annotate(can_repeat=Exists(active(r).filter(
            pk=OuterRef("pk"), kind__in=("payroll", "overhead"),
            currency=r.currency, schedule__isnull=True,
        )))
        .order_by("-pk")
    )
    return page(
        request,
        "report.html",
        "Profit and loss",
        data=data,
        dashboard=dashboard(data),
        periods=periods(today),
        r=r,
        form=form,
        snapshots=ReviewSnapshot.objects.filter(region=r).order_by("-month"),
        kinds=KINDS,
        entries=Paginator(entries, 30).get_page(
            request.GET.get("page")
        ),
    )


@require_GET
def snapshot(request, pk):
    s = get_object_or_404(ReviewSnapshot, region__in=regions_for(request.user), pk=pk)
    if request.GET.get("format"):
        return export(s.report, request.GET["format"], state="Saved review")
    return page(request, "report.html", "Monthly review", data=s.report, snapshot=s, dashboard=dashboard(s.report))


@require_GET
def file(request, pk):
    e = get_object_or_404(Entry, region__in=regions_for(request.user), pk=pk)
    if not e.evidence:
        raise Http404
    response = FileResponse(
        e.evidence.open("rb"),
        as_attachment=True,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_http_methods(["GET", "POST"])
def create(request, region_id, kind):
    r = scope(request, region_id)
    if kind not in KINDS:
        raise Http404
    initial = {}
    if request.GET.get("repeat", "").isdecimal() and kind in ("overhead", "payroll"):
        old = get_object_or_404(Entry, region=r, kind=kind, pk=request.GET["repeat"])
        initial = dict(
            old.details,
            description=old.description,
            employee=old.employee_id,
            amount=old.amount,
            date=region_today(r).replace(day=1),
        )
    form = Posting(
        request.POST if request.method == "POST" else None,
        request.FILES or None,
        region=r,
        kind=kind,
        initial=initial,
    )
    if request.method == "POST" and form.is_valid():
        try:
            entry = post(request.user, r, kind, form)
        except ValidationError as ex:
            form.add_error(None, " ".join(ex.messages))
        except IntegrityError:
            form.add_error(None, "Duplicate entry. Review the history.")
        else:
            messages.success(request, f"Recorded {entry}.")
            return redirect("finance:report", region_id=r.pk)
    return page(request, "record.html", KINDS[kind], form=form, r=r, kind=kind)


@require_http_methods(["GET", "POST"])
def vehicles(request, region_id=None, pk=None):
    manager = region_id is not None
    if manager:
        r = scope(request, region_id)
    else:
        r = access.require_submit(request.user).region
    rows = Vehicle.objects.filter(region=r)
    if not manager:
        rows = rows.filter(employee=request.user.employee)
    instance = get_object_or_404(rows, pk=pk) if pk else Vehicle(region=r)
    fields = ["plate", "details", "ownership"] + (
        ["employee", "state"] if manager else []
    )
    form = forms.modelform_factory(Vehicle, fields=fields)(
        request.POST if request.method == "POST" else None, instance=instance
    )
    if manager:
        form.fields["employee"].queryset = w.EmployeeProfile.objects.filter(region=r)
    if request.method == "POST" and form.is_valid():
        v = form.save(commit=False)
        if not manager:
            v.employee = request.user.employee
        v.plate = plate_key(v.plate)
        try:
            with transaction.atomic():
                if pk:
                    current = rows.select_for_update().get(pk=pk)
                    if current.plate != v.plate and Expense.objects.filter(vehicle_id=pk).exists():
                        form.add_error("plate", "This plate has claims. Register a different vehicle separately.")
                        raise ValidationError("Vehicle history exists.")
                v.full_clean()
                v.save()
                VehicleHistory.objects.create(
                    vehicle=v,
                    actor=request.user,
                    snapshot=dict(
                        plate=v.plate,
                        employee=v.employee.employee_id,
                        state=v.state,
                        details=v.details,
                        ownership=v.ownership,
                    ),
                )
        except (ValidationError, IntegrityError):
            form.add_error(
                None,
                "Check the vehicle number and assignment. This registration may already exist.",
            )
        else:
            return (
                redirect("finance:fleet", region_id=r.pk)
                if manager
                else redirect("finance:vehicles")
            )
    month = region_today(r).replace(day=1)
    expenses = Expense.objects.filter(
        region=r, status=Expense.Status.APPROVED, incurred_on__gte=month,
        incurred_on__lte=region_today(r), currency=r.currency,
    ).exclude(vehicle_number="")
    if not manager:
        expenses = expenses.filter(employee=request.user.employee)
    totals = {}
    for plate, category, amount in expenses.values_list("vehicle_number", "category", "amount"):
        row = totals.setdefault(plate_key(plate), dict(fuel=0, workshop=0, total=0))
        row["total"] += amount
        if category == "fuel":
            row["fuel"] += amount
        if category in ("vehicle_maintenance", "vehicle_repair"):
            row["workshop"] += amount
    return page(
        request,
        "record.html",
        "Vehicle register",
        form=form,
        r=r,
        vehicles=rows,
        vehicle_totals=sorted(totals.items()), month=month,
        manager=manager,
        history=(
            VehicleHistory.objects.filter(vehicle__region=r).order_by("-pk")[:50]
            if manager
            else None
        ),
    )


@require_http_methods(["GET", "POST"])
def category(request, region_id):
    r = scope(request, region_id)
    form = forms.modelform_factory(Category, fields=["name"])(request.POST or None)
    if request.method == "POST" and form.is_valid():
        Category.objects.get_or_create(
            region=r,
            name=form.cleaned_data["name"].upper(),
            defaults={"actor": request.user},
        )
        return redirect("finance:category", region_id=r.pk)
    return page(
        request,
        "record.html",
        "Expense subcategories",
        form=form,
        r=r,
        categories=Category.objects.filter(region=r),
    )


@require_GET
def updates(request):
    rows = access.readable_expenses(request.user)
    events = (
        ExpenseEvent.objects.filter(expense__in=rows)
        .select_related("expense__employee__user", "expense__region")
        .order_by("-pk")
    )
    return page(
        request, "desk.html", "Expense notifications", events=events[:100], inbox=True
    )
