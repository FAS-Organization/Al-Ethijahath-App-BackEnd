"""Admin-only draft checks. Parent locks are held by Django's atomic change form."""
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from . import models as m
from .work_lifecycle import work_open


def normalized(value):
    return "".join(value.casefold().split())


def duplicate_check(item, rows, confirmed):
    quote = isinstance(item, m.QuotationLine)
    if quote and not item.finding_id:
        return
    fields = ("description",) if quote else ("component", "action_taken", "work_performed")
    similar = []
    for row in rows:
        if row.finding_id != item.finding_id or (item.pk and row.pk == item.pk):
            continue
        if quote and row.category != item.category:
            continue
        if all(normalized(getattr(row, k)) == normalized(getattr(item, k)) for k in fields):
            raise ValidationError("Duplicate entry. Update the existing line instead.")
        if item.finding_id:
            similar.append(row.description if quote else row.work_performed)
    if similar and not confirmed:
        raise ValidationError(
            "This finding already has related entries: %(items)s. "
            "Check the confirmation box only for a separate item.",
            params={"items": " / ".join(s[:120] for s in similar[:5])},
        )


def eligible(user, card):
    return bool(
        card and card.status == "draft" and card.technician.user_id == user.pk
        and user.has_perms(("web.change_jobcompletioncard", "web.add_completionworkitem",
                            "web.change_completionworkitem", "web.view_jobassignment",
                            "web.view_inspectionreport"))
        and card.assignment_id and card.assignment.status == "accepted"
        and card.assignment.technician_id == card.technician_id
        and card.assignment.job_equipment_id == card.job_equipment_id
        and card.assignment.purpose == "repair" and work_open(card.job_equipment)
    )


def sources(user, card):
    if not eligible(user, card):
        return m.QuotationLine.objects.none()
    from .repair_inspection import approved_inspection
    report = approved_inspection(user, card.assignment)
    if not report:
        return m.QuotationLine.objects.none()
    return m.QuotationLine.objects.filter(
        quotation__status="approved", quotation__job_equipment_id=card.job_equipment_id,
        quotation__inspection_report=report, category__in=("part", "labor", "service"),
    ).exclude(completion_items__card=card).select_related("finding")


def lock_card(pk):
    card = m.JobCompletionCard.objects.select_for_update().get(pk=pk)
    if card.assignment_id:
        card.assignment = m.JobAssignment.objects.select_for_update().get(pk=card.assignment_id)
    return card


class LineSelect(forms.Select):
    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        line = getattr(option["value"], "instance", None)
        if line:
            option["attrs"].update({
                "data-component": line.finding.component if line.finding else line.description[:200],
                "data-work": line.description, "data-finding": line.finding_id or "",
            })
        return option


class SourceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f"#{obj.pk} · {obj.get_category_display()} · {obj.description} (planned {obj.quantity})"


class WorkForm(forms.ModelForm):
    quotation_item = SourceField(queryset=m.QuotationLine.objects.none(), required=False,
                                 empty_label="Manual entry", widget=LineSelect(
                                     attrs={"data-depends-on": "card"}))
    separate_item = forms.BooleanField(required=False, label="I confirm this is a separate activity")

    class Media:
        js = ("web/completion-source.js",)

    class Meta:
        model = m.CompletionWorkItem
        fields = ("card", "quotation_item", "finding", "component", "work_performed",
                  "action_taken", "quantity_used", "remarks", "separate_item")


def checked_form(base, request):
    class Checked(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if "quotation_item" not in self.fields:
                return
            if self.instance.pk or "card" not in self.fields:
                self.fields["quotation_item"].disabled = True
                self.fields["quotation_item"].widget = forms.HiddenInput()
                if self.instance.source_line_id and "finding" in self.fields:
                    self.fields["finding"].disabled = True
                    self.fields["finding"].queryset = m.InspectionFinding.objects.filter(
                        pk=self.instance.finding_id
                    )
                    self.fields["finding"].label_from_instance = lambda obj: obj.component
                return
            value = self["card"].value()
            if not self.is_bound:
                value = request.GET.get("choice_card", value)
            try:
                card = self.fields["card"].queryset.filter(pk=value).first() if value else None
            except (ValueError, TypeError, OverflowError):
                card = None
            self.fields["quotation_item"].queryset = sources(request.user, card)

        def clean(self):
            data = super().clean()
            quote = self._meta.model is m.QuotationLine
            key = "quotation" if quote else "card"
            parent = data.get(key)
            if not parent or self.errors:
                return data
            if quote:
                parent = m.Quotation.objects.select_for_update().get(pk=parent.pk)
            else:
                parent = lock_card(parent.pk)
            if parent.status != "draft":
                raise ValidationError("This draft has already been submitted.")
            if self.instance.pk:
                original = self._meta.model.objects.select_for_update().get(pk=self.instance.pk)
                if not quote and original.source_line_id and original.card_id != parent.pk:
                    raise ValidationError("Keep the item on its original document.")
            if not quote and data.get("quotation_item"):
                line = sources(request.user, parent).filter(pk=data["quotation_item"].pk).first()
                if not line:
                    raise ValidationError("This quotation item is no longer available.")
                self.instance.source_line = line
                data["finding"] = line.finding
            return data

        def _post_clean(self):
            super()._post_clean()
            if self.errors:
                return
            obj = self.instance
            quote = isinstance(obj, m.QuotationLine)
            parent = self.cleaned_data.get("quotation" if quote else "card")
            if parent is None:
                return
            rows = parent.lines.all() if quote else parent.work_items.all()
            try:
                duplicate_check(obj, rows, self.cleaned_data.get("separate_item"))
            except ValidationError as error:
                self.add_error(None, error)
    return Checked


class Activity(forms.Form):
    component = forms.CharField(max_length=200)
    work_performed = forms.CharField(label="Actual work performed")
    action_taken = forms.CharField(max_length=100)
    quantity_used = forms.DecimalField(max_digits=12, decimal_places=3, min_value=0,
                                       help_text="Actual quantity used. Enter 0 if none.")


class CompletionTools:
    def get_urls(self):
        return [path("<int:pk>/work/", self.admin_site.admin_view(self.manage_work),
                     name="web_completion_work")] + super().get_urls()

    def action_links(self, request, obj, links):
        if eligible(request.user, obj):
            url = reverse("admin:web_completion_work", args=[obj.pk])
            if sources(request.user, obj).exists():
                yield format_html('<a href="{}#import">Import quotation items</a>', url)
            yield format_html('<a href="{}">Manage work items</a>', url)
        yield from super().action_links(request, obj, links)

    @transaction.atomic
    def manage_work(self, request, pk):
        get_object_or_404(self.get_queryset(request), pk=pk)
        card = lock_card(pk)
        if not eligible(request.user, card) or not self.has_change_permission(request, card):
            raise PermissionDenied
        rows = list(card.work_items.select_for_update().order_by("pk"))
        url = reverse("admin:web_completion_work", args=[pk])
        error = ""
        if request.method == "POST" and request.POST.get("remove"):
            if not request.POST["remove"].isascii() or not request.POST["remove"].isdigit() or len(request.POST["remove"]) > 18:
                raise PermissionDenied
            item = get_object_or_404(card.work_items, pk=request.POST["remove"],
                                     source_line__isnull=False, created_by=request.user)
            if request.POST.get("confirm_remove") == str(item.pk):
                self.log_change(request, card, f"Removed imported draft item {item.pk}")
                item.delete()
                return redirect(url)
            error = "Confirm removal beside the selected imported item."
        selected = set(request.POST.getlist("include"))
        choices = []
        new = []
        for line in sources(request.user, card):
            include = str(line.pk) in selected
            form = Activity(request.POST if include else None, prefix=str(line.pk), initial={
                "component": line.finding.component if line.finding else line.description[:200],
                "work_performed": line.description,
            })
            choices.append((line, form, include))
            if include and form.is_valid():
                item = m.CompletionWorkItem(card=card, source_line=line, finding=line.finding,
                                            created_by=request.user, **form.cleaned_data)
                try:
                    item.full_clean()
                    duplicate_check(item, rows + new, request.POST.get("separate_item"))
                    new.append(item)
                except ValidationError as exc:
                    form.add_error(None, ValidationError(exc.messages))
        if request.method == "POST" and not error:
            if not selected or len(new) != len(selected):
                error = "Select available items and correct the highlighted fields. Nothing was added."
            elif not request.POST.get("performed"):
                error = "Confirm the actual work and quantities before importing."
            else:
                for item in new:
                    item.save()
                    self.admin_site.get_model_admin(m.CompletionWorkItem).log_addition(
                        request, item, "Imported approved quotation item")
                self.message_user(request, f"Added {len(new)} draft work items.", messages.SUCCESS)
                return redirect(url)
        return render(request, "admin/completion_work.html", {
            **self.admin_site.each_context(request), "title": f"Draft work · {card.job_equipment.reference}",
            "card": card, "rows": rows, "choices": choices, "error": error,
        })
