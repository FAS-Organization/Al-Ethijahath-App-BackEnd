"""Personal admin inbox. Staff events use staff: keys and a linked admin record."""
from datetime import timedelta

from django import forms
from django.contrib import admin
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .models import Notification
from .portal_admin import scoped


LINKS = ("assignment", "appointment", "job_equipment", "invoice", "quotation", "document")


def personal(request):
    user = request.user
    if not user.is_active or not user.is_staff:
        return Notification.objects.none()
    rows = Notification.objects.filter(recipient=user, event_key__startswith="staff:")
    if not rows.exists():
        return rows.none()
    # Check every linked record, including after a role or region change.
    linked = Q()
    for field in LINKS:
        model = Notification._meta.get_field(field).related_model
        model_admin = admin.site.get_model_admin(model)
        empty = Q(**{field + "__isnull": True})
        linked |= ~empty
        if model_admin.has_view_permission(request):
            allowed = scoped(model.objects.all(), user).order_by().values("pk")
            rows = rows.filter(empty | Q(**{field + "_id__in": allowed}))
        else:
            rows = rows.filter(empty)
    # Assignment replies are private to the dispatcher, even within one region.
    if not user.is_superuser:
        rows = rows.filter(
            Q(assignment=None) | Q(assignment__technician__user=user) | Q(assignment__assigned_by=user)
        )
    return rows.filter(linked)


def summary(request):
    rows = personal(request)
    return {"latest": rows[:5], "unread": rows.filter(read_at=None).count()}


@require_GET
def preview(request):
    return render(request, "admin/staff_preview.html", summary(request))


class Filters(forms.Form):
    state = forms.ChoiceField(required=False, label="Read status", choices=[
        ("", "All"), ("unread", "Unread"), ("read", "Read"),
    ])
    event = forms.ChoiceField(required=False, label="Type")
    period = forms.ChoiceField(required=False, label="Date", choices=[
        ("", "Any date"), ("1", "Last 24 hours"), ("7", "Last 7 days"), ("30", "Last 30 days"),
    ])


@require_http_methods(["GET", "POST"])
def inbox(request):
    rows = personal(request)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "all":
            rows.filter(read_at=None).update(read_at=timezone.now(), updated_at=timezone.now())
        elif action in ("read", "open"):
            pk = request.POST.get("note", "")
            if not pk.isascii() or not pk.isdigit() or len(pk) > 18:
                raise Http404
            note = get_object_or_404(rows, pk=pk)
            if action == "open":
                # Never redirect to arbitrary text stored in destination_path.
                obj = next(getattr(note, f) for f in LINKS if getattr(note, f + "_id"))
                model_admin = admin.site.get_model_admin(type(obj))
                if not model_admin.has_view_permission(request, obj):
                    raise Http404
                url = reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change",
                              args=[obj.pk])
            rows.filter(pk=pk, read_at=None).update(read_at=timezone.now(), updated_at=timezone.now())
            if action == "open":
                return redirect(url)
        else:
            raise Http404
        return redirect(request.get_full_path())

    form = Filters(request.GET)
    types = set(rows.order_by().values_list("event_type", flat=True).distinct())
    form.fields["event"].choices = [("", "All types")] + [
        (key, label) for key, label in Notification.Event.choices if key in types
    ]
    if form.is_valid():
        data = form.cleaned_data
        if data["state"]:
            rows = rows.filter(read_at__isnull=data["state"] == "unread")
        if data["event"]:
            rows = rows.filter(event_type=data["event"])
        if data["period"]:
            rows = rows.filter(created_at__gte=timezone.now() - timedelta(days=int(data["period"])))
    return render(request, "admin/staff_inbox.html", {
        **admin.site.each_context(request), "title": "My notifications", "filters": form,
        "page": Paginator(rows, 25).get_page(request.GET.get("page")),
    })
