from datetime import date, timedelta
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.shortcuts import redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_GET
from . import controls as c
from .models import Entry, Schedule, PeriodEvent, SalaryRevision, Alert
from .access import is_manager, require_submit
from .views import page
from .workspace import scope
from .posting import active, Posting, post, region_today
from .reporting import regions_for
from .exports import export


@require_http_methods(["GET", "POST"])
def controls(request, region_id):
    r = scope(request, region_id)
    c.generate(r)
    from .models import AlertPolicy

    policy = AlertPolicy.objects.filter(region=r).last()
    limits = forms.modelform_factory(
        AlertPolicy, fields=["claim_limit", "vehicle_limit"]
    )(
        request.POST if request.POST.get("action") == "limits" else None,
        initial={
            "claim_limit": policy.claim_limit if policy else 0,
            "vehicle_limit": policy.vehicle_limit if policy else 0,
        },
    )
    if request.method == "POST":
        try:
            with transaction.atomic():
                r = regions_for(request.user).select_for_update().get(pk=r.pk)
                action = request.POST.get("action")
                key = request.POST.get("key", "")
                if action == "limits":
                    if not limits.is_valid():
                        raise ValidationError(
                            "Use non-negative limits with up to two decimal places."
                        )
                    AlertPolicy.objects.create(
                        region=r, actor=request.user, **limits.cleaned_data
                    )
                elif action in ("close", "open"):
                    m = date.fromisoformat(request.POST.get("month", "") + "-01")
                    c.change_period(
                        request.user,
                        r,
                        m,
                        action == "close",
                        request.POST.get("reason", ""),
                    )
                elif action == "start":
                    x = get_object_or_404(
                        active(r),
                        pk=int(key),
                        kind__in=["payroll", "overhead"],
                        currency=r.currency,
                    )
                    Schedule.objects.create(
                        template=x,
                        actor=request.user,
                        next_month=max(
                            c.following(x.date.replace(day=1)),
                            region_today(r).replace(day=1),
                        ),
                    )
                elif action == "stop":
                    s = get_object_or_404(
                        Schedule, template__region=r, pk=int(key), stopped=None
                    )
                    s.stopped = timezone.now()
                    s.stopped_by = request.user
                    s.save()
                    c.pending(r).filter(schedule=s).update(skipped_by=request.user)
                elif action == "skip":
                    c.pending(r).filter(pk=int(key)).update(skipped_by=request.user)
                else:
                    raise ValueError()
        except (IntegrityError, ValueError, OverflowError):
            messages.error(request, "Check the month or existing schedule.")
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect("finance:controls", r.pk)
    return page(
        request,
        "controls.html",
        "Monthly controls",
        r=r,
        limits=limits,
        plans=Schedule.objects.filter(template__region=r, stopped=None),
        drafts=c.pending(r),
        history=PeriodEvent.objects.filter(region=r).defer("report").order_by("-pk"),
        revisions=SalaryRevision.objects.filter(salary__region=r).order_by("-pk"),
    )


@require_http_methods(["GET", "POST"])
def review(request, region_id, pk, mode):
    r = scope(request, region_id)
    correcting = mode == "correct"
    if correcting:
        x = get_object_or_404(active(r), pk=pk, kind="payroll")
        m = x.date
    else:
        proposal = get_object_or_404(c.pending(r), pk=pk)
        x = proposal.schedule.template
        m = proposal.month
    initial = dict(
        x.details,
        description=x.description,
        employee=x.employee_id,
        amount=x.amount,
        date=m,
        reference=x.reference if correcting else f"REC-{proposal.pk}-{m:%Y%m}",
    )
    form = Posting(
        request.POST if request.method == "POST" else None,
        request.FILES or None,
        region=r,
        kind=x.kind,
        initial=initial,
    )
    for k in ["date", "employee"] + (
        ["description", "reference"] if correcting else []
    ):
        if k in form.fields:
            form.fields[k].disabled = True
    if correcting:
        form.fields.pop("evidence")
        form.fields["reason"] = forms.CharField(max_length=300)
        form.fields["version"] = forms.IntegerField(
            initial=SalaryRevision.objects.filter(salary=x).count(),
            widget=forms.HiddenInput,
        )
    if request.method == "POST" and form.is_valid():
        try:
            if correcting:
                c.correct_salary(
                    request.user,
                    x,
                    form,
                    form.cleaned_data["reason"],
                    form.cleaned_data["version"],
                )
            else:
                with transaction.atomic():
                    regions_for(request.user).select_for_update().get(pk=r.pk)
                    p = get_object_or_404(
                        c.pending(r).select_for_update(of=("self",)), pk=pk
                    )
                    if not active(r).filter(pk=x.pk, currency=r.currency).exists():
                        raise ValidationError("Template unavailable.")
                    # Include the locked fields when the posting service revalidates.
                    payload = request.POST.copy()
                    payload["date"] = m.isoformat()
                    if x.employee_id:
                        payload["employee"] = str(x.employee_id)
                    form.data = payload
                    p.posted = post(request.user, r, x.kind, form)
                    p.save(update_fields=["posted"])
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        except IntegrityError:
            form.add_error(None, "Already recorded. Review the month.")
        else:
            messages.success(request, "Saved with history.")
            return redirect("finance:controls", r.pk)
    return page(
        request,
        "record.html",
        "Correct salary" if correcting else "Review monthly entry",
        r=r,
        form=form,
        kind=mode,
    )


@require_GET
def archive(request, pk):
    s = get_object_or_404(
        PeriodEvent, pk=pk, region__in=regions_for(request.user), closed=True
    )
    if request.GET.get("format"):
        return export(s.report, request.GET["format"])
    return page(request, "report.html", "Closed month", snapshot=s, data=s.report)


def alerts(user):
    rows = Alert.objects.filter(recipient=user)
    if is_manager(user):
        return rows.filter(region__in=regions_for(user))
    require_submit(user)
    return rows.filter(manager=False)


@require_http_methods(["GET", "POST"])
def inbox(request):
    rows = alerts(request.user)
    if request.method == "POST":
        rows.update(read=True)
        return redirect("finance:alerts")
    return page(
        request, "alerts.html", "Finance alerts", alerts=rows.order_by("-pk")[:100]
    )
