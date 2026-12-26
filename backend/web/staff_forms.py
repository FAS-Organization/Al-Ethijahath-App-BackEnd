"""Small staff forms for operations that capture evidence or change a customer balance."""

import json
from datetime import timezone as datetime_timezone
from decimal import Decimal
from uuid import UUID, uuid4

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_GET

from customer import decisions, ledger, rentals, schedule
from . import models as m
from . import dispatch, operations, publication, revisions, invoice_sources as sources
from .admin_fields import UTCDateTimeField
from .admin_labels import ADMIN_LABELS, staff_label
from .appointment_schedule import ACTIVE_APPOINTMENT_STATUSES
from .portal_admin import (
    inspection_replacement_notice,
    scoped,
    with_inspection_replacement,
)
from .staff_files import link


class Credit(forms.Form):
    number = forms.CharField(max_length=80, label="Credit note number")
    amount = forms.DecimalField(min_value=Decimal("0.01"), decimal_places=2)
    reason = forms.CharField(widget=forms.Textarea)


class Pay(forms.Form):
    amount = forms.DecimalField(min_value=Decimal("0.01"), decimal_places=2)
    method = forms.ChoiceField(choices=m.Payment._meta.get_field("method").choices)
    paid_at = UTCDateTimeField(label="Paid at", initial=timezone.now)
    transaction_reference = forms.CharField(required=False)
    corrects_id = forms.ModelChoiceField(
        queryset=m.Payment.objects.none(), required=False, label="Voided payment being replaced"
    )
    idempotency_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)


class Reason(forms.Form):
    reason = forms.CharField(widget=forms.Textarea)


class IssueDocument(forms.Form):
    discount = forms.DecimalField(
        min_value=0, decimal_places=2, required=False, label="Discount (optional override)"
    )
    tax_amount = forms.DecimalField(
        min_value=0, decimal_places=2, required=False, label="Tax (optional override)"
    )


class IssueQuote(IssueDocument):
    expires_at = UTCDateTimeField(label="Quotation expiry")


class ImportQuotationLines(forms.Form):
    lines = forms.ModelMultipleChoiceField(
        queryset=m.QuotationLine.objects.none(), widget=forms.CheckboxSelectMultiple,
        label="Available approved quotation lines",
        help_text="Select full lines from one or more quotations for this job. Already reserved or invoiced lines are excluded.",
    )


class RemoveQuotationLines(forms.Form):
    lines = forms.ModelMultipleChoiceField(
        queryset=m.InvoiceLine.objects.none(), widget=forms.CheckboxSelectMultiple,
        label="Imported quotation lines",
        help_text="Remove selected draft lines only. Their original approved quotation lines become available again.",
    )


class AddPendingCharges(forms.Form):
    charges = forms.ModelMultipleChoiceField(
        queryset=m.PendingServiceCharge.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label="Pending charges",
        help_text="Each selected charge becomes its own invoice line.",
    )


class RemovePendingChargeLines(forms.Form):
    lines = forms.ModelMultipleChoiceField(
        queryset=m.InvoiceLine.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label="Linked invoice lines",
        help_text="Removing a line releases its pending charge.",
    )


class DiscardDraftInvoice(forms.Form):
    confirm = forms.BooleanField(
        label="Discard this draft and its invoice lines",
        help_text="Linked pending charges become available for another invoice.",
    )


class TechnicianSignature(forms.Form):
    technician_signature = forms.ImageField(
        widget=forms.ClearableFileInput(attrs={"data-signature-pad": "true"}),
        label="Signature captured on the technician's tablet",
    )


class Tablet(forms.Form):
    signer = forms.ChoiceField(label="Customer signer")
    customer_signature = forms.ImageField(
        widget=forms.ClearableFileInput(attrs={"data-signature-pad": "true"}),
        label="Customer signature captured on site",
    )
    technician_signature = forms.ImageField(
        widget=forms.ClearableFileInput(attrs={"data-signature-pad": "true"}),
        required=False,
        label="Technician signature (if not recorded yet)",
    )


class QuoteReply(forms.Form):
    version = forms.IntegerField(min_value=1)
    email_request = forms.ModelChoiceField(
        queryset=m.QuoteEmailRequest.objects.none(), label="Sent quotation email"
    )
    sender = forms.EmailField(label="Registered account address that replied")
    cc = forms.EmailField(label="Copied purchasing contact or approver")
    signer_name = forms.CharField()
    role = forms.CharField()
    purchase_order_note = forms.CharField(label="Purchase order reference or no-PO statement")
    email_evidence = forms.FileField(label="Original email evidence")


class RentalReview(forms.Form):
    status = forms.ChoiceField(
        choices=[("confirmed", "Confirmed by phone"), ("rejected", "Declined")]
    )
    reason = forms.CharField(required=False, widget=forms.Textarea)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("status") == "confirmed":
            for key in self.fields:
                if key.startswith("confirmed_") and cleaned.get(key) is None:
                    self.add_error(key, "Enter the confirmed quantity, or 0 if not supplied.")
        return cleaned


class RentalReturnReview(forms.Form):
    return_id = forms.ModelChoiceField(queryset=m.RentalReturn.objects.none(), label="Pending return")
    status = forms.ChoiceField(choices=[("confirmed", "Physically returned and ready to rent"), ("rejected", "Decline")])
    reason = forms.CharField(required=False, widget=forms.Textarea)


class VisitReview(forms.Form):
    class Media:
        js = ("web/appointment-overlap.js", "web/visit-review-fields.js")

    action = forms.ChoiceField(
        choices=[
            ("confirm", "Confirm exact times"),
            ("alternative", "Offer another date"),
            ("reject", "Decline"),
        ]
    )
    date = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"}), label="Alternative date"
    )
    start = UTCDateTimeField(label="Confirmed start", required=False)
    end = UTCDateTimeField(label="Confirmed end", required=False)
    notes = forms.CharField(required=False, widget=forms.Textarea)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:
            action = self.data.get("action")
            for name, relevant_action in (("date", "alternative"), ("start", "confirm"), ("end", "confirm")):
                # Ignore irrelevant fields, including stale values posted without JavaScript.
                self.fields[name].disabled = action != relevant_action
                self.fields[name].required = action == relevant_action


class Dispatch(forms.Form):
    technician_id = forms.ModelChoiceField(
        queryset=m.EmployeeProfile.objects.none(), label="Regional technician"
    )
    purpose = forms.ChoiceField(choices=m.JobAssignment.Purpose.choices)
    instructions = forms.CharField(widget=forms.Textarea, required=False)
    reason = forms.CharField(required=False, label="Reason for reassignment")


class AnswerAssignment(forms.Form):
    status = forms.ChoiceField(choices=[("accepted", "Accept"), ("declined", "Decline")])
    reason = forms.CharField(required=False, label="Reason if declined")


class Progress(forms.Form):
    status = forms.ChoiceField(
        choices=[
            (k, v)
            for k, v in m.JobEquipment.Status.choices
            if k
            in (
                "inspection",
                "quotation",
                "awaiting_approval",
                "scheduled",
                "awaiting_parts",
                "in_progress",
                "on_hold",
            )
        ]
    )
    message = forms.CharField(required=False, max_length=2500, widget=forms.Textarea)
    visibility = forms.ChoiceField(choices=m.Visibility.choices)
    estimated_completion = UTCDateTimeField(label="Estimated completion", required=False)


TASKS = {
    "inspection-revision": (
        m.InspectionReport, "change_inspectionreport", "Create revision",
        forms.Form, revisions.create_revision, {"model": m.InspectionReport},
    ),
    "quotation-revision": (
        m.Quotation, "change_quotation", "Create revision",
        forms.Form, revisions.create_revision, {"model": m.Quotation},
    ),
    "inspection-finalize": (
        m.InspectionReport,
        "change_inspectionreport",
        "Finalize internal report",
        forms.Form,
        operations.finalize_internal_report,
        {},
    ),
    "assign": (
        m.JobEquipment,
        "assign_technician",
        "Assign technician",
        Dispatch,
        dispatch.assign,
        {},
    ),
    "assignment-respond": (
        m.JobAssignment,
        "respond_to_assignment",
        "Respond to assignment",
        AnswerAssignment,
        dispatch.respond,
        {},
    ),
    "service-progress": (
        m.JobEquipment,
        "add_serviceupdate",
        "Record service progress",
        Progress,
        dispatch.progress,
        {},
    ),
    "invoice-credit": (
        m.Invoice,
        "add_creditnote",
        "Issue a credit note",
        Credit,
        ledger.issue_credit_note,
        {},
    ),
    "invoice-pay": (m.Invoice, "add_payment", "Record payment", Pay, operations.record_payment, {}),
    "invoice-void": (
        m.Invoice,
        "change_invoice",
        "Void invoice",
        Reason,
        operations.void_entry,
        {"kind": "invoice"},
    ),
    "payment-void": (
        m.Payment,
        "change_payment",
        "Void payment entry",
        Reason,
        operations.void_entry,
        {"kind": "payment"},
    ),
    "invoice-issue": (
        m.Invoice,
        "change_invoice",
        "Issue invoice and generate its PDF",
        IssueDocument,
        operations.issue,
        {"kind": "invoice"},
    ),
    "invoice-import-quotation": (
        m.Invoice, "change_invoice", "Import approved quotation lines",
        ImportQuotationLines, operations.import_quotation_lines, {},
    ),
    "invoice-remove-quotation": (
        m.Invoice, "change_invoice", "Remove imported quotation lines",
        RemoveQuotationLines, operations.remove_draft_invoice_content, {"quotation": True},
    ),
    "invoice-add-charges": (
        m.Invoice, "change_invoice", "Add from pending charge",
        AddPendingCharges, operations.add_pending_charges, {},
    ),
    "invoice-remove-charges": (
        m.Invoice, "change_invoice", "Remove pending charge lines",
        RemovePendingChargeLines, operations.remove_draft_invoice_content, {},
    ),
    "invoice-discard": (
        m.Invoice, "delete_invoice", "Discard draft invoice",
        DiscardDraftInvoice, operations.remove_draft_invoice_content, {"discard": True},
    ),
    "quotation-issue": (
        m.Quotation,
        "change_quotation",
        "Issue quotation and generate PDF",
        IssueQuote,
        operations.issue,
        {"kind": "quotation"},
    ),
    "quotation-reply": (
        m.Quotation,
        "verify_quotation_reply",
        "Verify a quotation reply",
        QuoteReply,
        decisions.verify_reply,
        {},
    ),
    "report-return": (
        m.EmailApprovalSubmission,
        "verify_email_approval",
        "Verify signed report PDF",
        forms.Form,
        decisions.verify_return,
        {},
    ),
    "rental-review": (
        m.RentalOrder,
        "change_rentalorder",
        "Record rental outcome",
        RentalReview,
        rentals.review,
        {},
    ),
    "rental-return": (
        m.RentalOrder, "change_rentalorder", "Review rental return",
        RentalReturnReview, rentals.review_return, {},
    ),
    "visit-review": (
        m.RescheduleRequest,
        "change_reschedulerequest",
        "Review reschedule request",
        VisitReview,
        schedule.review,
        {},
    ),
}
for kind, (model, _) in publication.SOURCES.items():
    TASKS[kind + "-publish"] = (
        model,
        "add_generateddocument",
        "Publish PDF",
        forms.Form,
        publication.publish_view,
        {"kind": kind},
    )
for kind, (model, _) in decisions.REPORTS.items():
    perm = "change_" + model._meta.model_name
    for name, title, form, view in [
        ("tablet", "Record on-site approval", Tablet, decisions.tablet),
        (
            "sign",
            "Record technician signature",
            TechnicianSignature,
            decisions.technician_signature,
        ),
        ("submit", "Submit this version for approval", forms.Form, operations.submit_report),
    ]:
        TASKS[kind + "-" + name] = (model, perm, title, form, view, {"kind": kind})


def task_available(user, task, obj, *, allow_empty_pending_charges=False):
    """Screen out actions that are clearly unavailable before rendering links."""
    if not user.has_perm("web." + TASKS[task][1]):
        return False
    if task == "inspection-finalize":
        return operations.can_finalize_internal_report(user, obj)
    if task in ("inspection-revision", "quotation-revision"):
        return revisions.can_revise(user, obj)
    kind, _, operation = task.partition("-")
    if operation == "publish":
        if kind == "quotation" and publication.quotation_is_historical(obj):
            return False
        return (
            obj.status in publication.PUBLISHABLE_STATUSES[kind]
            and getattr(obj, "purpose", "customer") == "customer"
        )
    if kind in ("inspection", "completion"):
        if obj.technician.user_id != user.pk or getattr(obj, "purpose", "customer") != "customer":
            return False
        if obj.assignment_id:
            assigned = obj.assignment.status == "accepted" and obj.assignment.technician_id == obj.technician_id
        else:
            assigned = obj.job_equipment.assigned_technician_id == obj.technician_id
        if operation == "submit":
            return assigned and obj.status == "draft"
        return assigned and obj.status == "pending_approval"
    if task in ("assign", "service-progress"):
        from .work_lifecycle import work_open
        return work_open(obj)
    if task == "assignment-respond":
        from .work_lifecycle import work_open
        return (work_open(obj.job_equipment) and obj.status == "pending"
                and obj.technician.user_id == user.pk)
    if task in ("invoice-issue", "quotation-issue"):
        return obj.status == "draft"
    if task == "invoice-import-quotation":
        return (obj.status == "draft" and user.has_perm("web.add_invoiceline")
                and sources.can_read_sources(user))
    if task == "invoice-remove-quotation":
        return (obj.status == "draft" and user.has_perm("web.delete_invoiceline")
                and obj.lines.filter(quotation_line__isnull=False).exists())
    if task == "invoice-add-charges":
        return (obj.status == "draft" and user.has_perms((
            "web.add_invoiceline", "web.change_pendingservicecharge",
        )) and (allow_empty_pending_charges or operations.available_pending_charges(obj).exists()))
    if task == "invoice-remove-charges":
        return obj.status == "draft" and user.has_perms((
            "web.delete_invoiceline", "web.change_pendingservicecharge",
        )) and obj.lines.filter(pendingservicecharge__isnull=False).exists()
    if task == "invoice-discard":
        return obj.status == "draft" and (
            user.has_perm("web.delete_invoiceline") or not obj.lines.exists()
        ) and (
            user.has_perm("web.change_pendingservicecharge")
            or not obj.lines.filter(pendingservicecharge__isnull=False).exists()
        )
    if task == "quotation-reply":
        return (obj.status == "sent" and bool(obj.expires_at) and not obj.is_expired
                and not publication.quotation_is_historical(obj))
    if task == "invoice-void":
        return obj.status == "issued" and not (obj.amount_paid or obj.amount_credited)
    if task == "invoice-pay":
        return obj.status == "issued" and obj.balance_due > 0
    if task == "invoice-credit":
        return obj.status == "issued"
    if task == "payment-void":
        return obj.status == "posted"
    if task == "report-return":
        return obj.status == "pending"
    if task == "rental-review":
        return obj.status == "processing"
    if task == "rental-return":
        return obj.status == "confirmed" and m.RentalReturn.objects.filter(line__order=obj, status="pending").exists()
    if task == "visit-review":
        return (obj.status in schedule.OPEN
                and obj.appointment_version == obj.appointment.schedule_version)
    return True


def set_record_choices(form, obj, user):
    if isinstance(form, RentalReview):
        for line in obj.items.select_related("item").order_by("item_id"):
            form.fields[f"confirmed_{line.pk}"] = forms.IntegerField(
                min_value=0, max_value=line.quantity, initial=line.quantity, required=False,
                label=f"Confirmed quantity — {line.name_snapshot}",
                widget=forms.NumberInput(attrs={"data-rental-quantity": "true", "step": 1}),
                help_text=f"Originally requested: {line.quantity}. Enter 0 if this item is not supplied.",
            )
    elif isinstance(form, RentalReturnReview):
        form.fields["return_id"].queryset = m.RentalReturn.objects.filter(
            line__order=obj, status="pending",
        ).select_related("line")
    elif isinstance(form, Dispatch):
        form.fields["technician_id"].queryset = m.EmployeeProfile.objects.filter(
            region_id=obj.job.region_id, user__is_staff=True, user__is_active=True,
            user__groups__name="Technician",
        ).exclude(user=user).select_related("user").order_by("employee_id")
    elif isinstance(form, QuoteReply):
        field = form.fields["email_request"]
        field.queryset = m.QuoteEmailRequest.objects.filter(
            document__quotation=obj, sent_at__isnull=False,
            recipient__iexact=obj.job_equipment.job.company.account_holder.email,
        ).select_related("document").order_by("-sent_at", "-pk")
        field.label_from_instance = lambda row: (
            f"{row.document.document_number} · {row.recipient} · "
            f"{timezone.localtime(row.sent_at):%d %b %Y %H:%M %Z}"
        )
    elif isinstance(form, Pay):
        available = Q(replacement__isnull=True)
        if form.is_bound:
            try:
                token = UUID(form.data.get("idempotency_key", ""))
            except ValueError:
                pass
            else:
                available |= Q(replacement__idempotency_key=token)
        field = form.fields["corrects_id"]
        field.queryset = obj.payments.filter(available, status="void").order_by("-paid_at", "-pk")
        field.label_from_instance = lambda row: (
            f"{row.transaction_reference or 'Payment #' + str(row.pk)} · "
            f"{obj.currency} {row.amount:.2f} · {timezone.localdate(row.paid_at):%d %b %Y}"
        )
    elif isinstance(form, ImportQuotationLines):
        field = form.fields["lines"]
        field.queryset = sources.available_sources(obj)
        field.label_from_instance = sources.source_label
    elif isinstance(form, RemoveQuotationLines):
        field = form.fields["lines"]
        field.queryset = obj.lines.filter(quotation_line__isnull=False).select_related(
            *ADMIN_LABELS[m.InvoiceLine][0],
        )
        if not user.has_perm("web.change_pendingservicecharge"):
            field.queryset = field.queryset.filter(pendingservicecharge__isnull=True)
        field.label_from_instance = staff_label
    elif isinstance(form, IssueDocument) and isinstance(obj, m.Invoice):
        lines = list(obj.lines.select_related("quotation_line__quotation"))
        if any(line.quotation_line_id for line in lines):
            form.fields["discount"].label = "Additional discount (non-quotation lines only)"
            form.fields["tax_amount"].label = "Additional tax (non-quotation lines only)"
            form.fields["discount"].help_text = form.fields["tax_amount"].help_text = (
                "Approved quotation discount and tax are calculated automatically."
            )
            if not any(not line.quotation_line_id for line in lines):
                form.fields["discount"].disabled = form.fields["tax_amount"].disabled = True
            try:
                discount, tax, manual = sources.source_amounts(lines)
                subtotal = sum((line.line_total for line in lines), Decimal("0"))
                form.source_summary = (
                    f"Subtotal {obj.currency} {subtotal:,.2f} · Approved discount {discount:,.2f} · "
                    f"Approved tax {tax:,.2f} · Total before additional adjustments "
                    f"{subtotal - discount + tax:,.2f} · Non-quotation subtotal {manual:,.2f}"
                )
            except ValidationError as exc:
                form.source_summary = " ".join(exc.messages)
    elif isinstance(form, AddPendingCharges):
        field = form.fields["charges"]
        field.label_from_instance = staff_label
        field.queryset = operations.available_pending_charges(obj).select_related(
            *ADMIN_LABELS[m.PendingServiceCharge][0],
        )
    elif isinstance(form, RemovePendingChargeLines):
        field = form.fields["lines"]
        field.label_from_instance = staff_label
        field.queryset = obj.lines.filter(
            pendingservicecharge__isnull=False,
        ).select_related(*ADMIN_LABELS[m.InvoiceLine][0])


def tablet_context(form, report, user, kind):
    company = report.job_equipment.job.company
    approvers = {
        str(row.pk): row for row in company.authorized_approvers.filter(is_active=True).order_by("name", "pk")
    }
    form.fields["signer"].choices = [
        ("", "Choose the customer signer"),
        ("account", f"{company.contact_name} (account holder)"),
        *((pk, f"{row.name} · {row.email}") for pk, row in approvers.items()),
    ]
    approvals = report.approvals.filter(decision="approved")
    signed = approvals.filter(signer_role="technician", signing_user=user).exists()
    if signed:
        form.fields.pop("technician_signature")
    pdf = None
    if user.has_perm("web.view_generateddocument"):
        signature_ids = list(approvals.order_by("pk").values_list("pk", flat=True))
        pdf = scoped(report.pdfs.all(), user).filter(
            status="ready",
            visibility="internal" if kind == "completion" else "customer",
            data_snapshot__source_status=report.status,
            data_snapshot__signature_ids=signature_ids,
        ).exclude(file="").order_by("-pk").first()
    return approvers, {
        "reference": report.job_equipment.reference,
        "version": report.version,
        "technician_signed": signed,
        "pdf_url": link("pdf", pdf.pk, "file") if pdf else None,
        "pdf_number": pdf.document_number if pdf else None,
    }


def attach_operation_errors(form, data):
    def error_text(value):
        if isinstance(value, dict):
            for key, nested in value.items():
                for message in error_text(nested):
                    yield f"{key}: {message}"
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from error_text(item)
        elif value:
            yield str(value)

    fallback = "The action could not be completed."
    if isinstance(data, dict) and data.get("code") == "validation_error":
        data = data.get("errors") or data.get("message")
    if not isinstance(data, dict):
        form.add_error(None, list(error_text(data)) or [fallback])
        return
    added = False
    for key, value in data.items():
        if key == "code" and key not in form.fields and ("message" in data or "detail" in data):
            continue
        errors = list(error_text(value))
        if not errors:
            continue
        if key in ("signer_name", "approver_id") and "signer" in form.fields:
            key = "signer"
        if key in form.fields and not form.fields[key].widget.is_hidden:
            form.add_error(key, errors)
        elif key in ("detail", "message", "non_field_errors", "__all__"):
            form.add_error(None, errors)
        else:
            form.add_error(None, [f"{key.replace('_', ' ').capitalize()}: {error}" for error in errors])
        added = True
    if not added:
        form.add_error(None, fallback)


def operation_pdf_url(user, task, obj, data):
    kind, _, action = task.rpartition("-")
    if (
        kind not in publication.SOURCES or action not in ("issue", "publish")
        or not user.has_perm("web.view_generateddocument")
    ):
        return None
    document_id = data.get("document" if action == "issue" else "id")
    _, source_field = publication.SOURCES[kind]
    if document_id and scoped(m.GeneratedDocument.objects.all(), user).filter(
        pk=document_id, status="ready", **{source_field: obj}
    ).exclude(file="").exists():
        return link("pdf", document_id, "file")
    return None


@require_GET
def appointment_overlap(request):
    user = request.user
    params = request.GET
    rows = scoped(m.ServiceAppointment.objects.all(), user)
    current = None
    pk_field = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    try:
        if params.get("request_id"):
            if not user.has_perm("web.change_reschedulerequest"):
                raise PermissionDenied()
            review = get_object_or_404(
                scoped(m.RescheduleRequest.objects.all(), user),
                pk=pk_field.clean(params["request_id"]),
            )
            current = review.appointment
            technician_id = current.technician_id
            field = UTCDateTimeField(label="Visit time", required=False)
            start, end = field.clean(params.get("start")), field.clean(params.get("end"))
        else:
            model_admin = admin.site.get_model_admin(m.ServiceAppointment)
            if params.get("appointment_id"):
                current = get_object_or_404(rows, pk=pk_field.clean(params["appointment_id"]))
                allowed = model_admin.has_change_permission(request, current)
            else:
                allowed = model_admin.has_add_permission(request)
            if not allowed:
                raise PermissionDenied()
            technician_id = pk_field.clean(params.get("technician"))
            if params.get("status") not in ACTIVE_APPOINTMENT_STATUSES:
                return JsonResponse({"conflicts": []})
            field = UTCDateTimeField(label="Visit time", required=False)
            start = field.clean(params.get("scheduled_start"))
            end = field.clean(params.get("scheduled_end"))
    except ValidationError:
        return JsonResponse({"conflicts": []})

    if not technician_id or start is None or end is None or end <= start:
        return JsonResponse({"conflicts": []})
    conflicts = rows.filter(
        technician_id=technician_id, status__in=ACTIVE_APPOINTMENT_STATUSES,
        scheduled_start__lt=end, scheduled_end__gt=start,
    )
    if current is not None:
        conflicts = conflicts.exclude(pk=current.pk)
    conflicts = conflicts.select_related("job_equipment").order_by("scheduled_start", "pk")
    return JsonResponse({
        "conflicts": [
            f"{visit.job_equipment.reference} · "
            f"{visit.scheduled_start.astimezone(datetime_timezone.utc):%d %b %Y %H:%M} to "
            f"{visit.scheduled_end.astimezone(datetime_timezone.utc):%d %b %Y %H:%M} UTC"
            for visit in conflicts[:5]
        ],
    })


def workflow(request, task, pk):
    if task not in TASKS:
        raise Http404
    model, permission, title, form_class, view, kwargs = TASKS[task]
    if not request.user.has_perm("web." + permission):
        raise PermissionDenied()
    queryset = scoped(model.objects.all(), request.user)
    if task == "inspection-tablet":
        queryset = with_inspection_replacement(queryset, request.user)

    obj = get_object_or_404(queryset, pk=pk)
    revising = task in ("inspection-revision", "quotation-revision")
    if revising or task in ("inspection-finalize", "invoice-import-quotation", "invoice-remove-quotation", "invoice-add-charges", "invoice-remove-charges", "invoice-discard", "rental-review", "rental-return"):
        if not task_available(request.user, task, obj, allow_empty_pending_charges=True):
            raise PermissionDenied()
    record_url = None
    if admin.site.get_model_admin(model).has_view_or_change_permission(request, obj):
        record_url = reverse(f"admin:web_{model._meta.model_name}_change", args=[obj.pk])

    if task == "invoice-add-charges" and not operations.available_pending_charges(obj).exists():
        # A bookmarked URL or an already-open form can outlive its selection.
        # Retain the permission/state checks above; do not execute an empty action.
        return render(request, "admin/portal_operation.html", {
            **admin.site.each_context(request),
            "title": title,
            "object": obj,
            "record_label": staff_label(obj),
            "record_url": record_url,
            "replacement_notice": "No pending charges available to add.",
        })

    if task == "inspection-tablet":
        notice = inspection_replacement_notice(obj)
        if notice is not None:
            return render(
                request,
                "admin/portal_operation.html",
                {
                    **admin.site.each_context(request),
                    "title": "Inspection report replaced",
                    "object": obj,
                    "record_label": staff_label(obj),
                    "replacement_notice": notice,
                    "record_url": record_url,
                },
            )

    initial = {"version": getattr(obj, "version", None)}
    if task == "assign" and request.GET.get("purpose") in m.JobAssignment.Purpose.values:
        initial["purpose"] = request.GET["purpose"]
    escalation = None
    if task == "assign" and "escalation" in request.GET:
        from .staff_inbox import personal, shortcut
        key = request.GET["escalation"]
        if not key.isascii() or not key.isdigit() or len(key) > 18:
            raise Http404
        note = get_object_or_404(
            personal(request), pk=key, event_type="dispatch_late", assignment__job_equipment=obj,
        )
        escalation = note.assignment
        if not shortcut(request, note, escalation):
            messages.warning(request, "This escalation is no longer actionable. Check the assignment.")
            return redirect("staff-inbox")
        title = "Reassign technician"
        initial["purpose"] = escalation.purpose
        kwargs = {**kwargs, "pending_assignment": escalation.pk}
    form = form_class(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        initial=initial,
    )
    set_record_choices(form, obj, request.user)
    if escalation:
        form.fields["purpose"].disabled = True
        form.fields["reason"].required = True
        field = form.fields["technician_id"]
        field.queryset = field.queryset.exclude(pk=escalation.technician_id)
        field.help_text = f"Replacing {escalation.technician.employee_id}. Choose a different technician."
    if task == "visit-review":
        from .work_lifecycle import work_open
        visit = obj.appointment
        # A current open request may still be declined when its work is closed
        # or its appointment has started. Never offer a new schedule in that case.
        if (not work_open(visit.job_equipment)
                or visit.status not in ("planned", "confirmed")
                or visit.actual_arrival or visit.actual_end):
            form.fields["action"].choices = [("reject", "Decline")]
            form.initial["action"] = "reject"
        form.fields["start"].widget.attrs.update({
            "data-appointment-overlap-url": reverse("portal-appointment-overlap"),
            "data-request-id": obj.pk,
        })
    visit_warnings = []
    if task == "assign":
        from .assignment_visits import warnings_for
        visit_warnings = list(warnings_for(request, obj, escalation))
    tablet = None
    if isinstance(form, Tablet):
        if not task_available(request.user, task, obj):
            raise PermissionDenied()
        approvers, tablet = tablet_context(form, obj, request.user, kwargs["kind"])

    if request.method == "POST" and form.is_valid():
        # Use the same authenticated, transactional handler as the tablet/API.
        # Django forms send blank optional fields. DRF should see them as omitted.
        post = request.POST.copy()
        for key, field in form.fields.items():
            if isinstance(field, UTCDateTimeField):
                value = form.cleaned_data[key]
                if value is not None:
                    post[key] = value.isoformat()
                else:
                    post.pop(key, None)
            elif post.get(key) == "" and not field.required:
                post.pop(key, None)
        if task == "rental-review" and form.cleaned_data["status"] == "confirmed":
            quantities = {key.removeprefix("confirmed_"): value
                          for key, value in form.cleaned_data.items() if key.startswith("confirmed_")}
            post["confirmed_quantities"] = json.dumps(quantities)
        if tablet is not None:
            signer = form.cleaned_data["signer"]
            post.pop("approver_id", None)
            if signer == "account":
                post["signer_name"] = obj.job_equipment.job.company.contact_name
            else:
                post["approver_id"] = signer
                post["signer_name"] = approvers[signer].name
        if escalation:
            post["purpose"] = escalation.purpose
        request.POST = post
        response = view(request, pk=pk, **kwargs)
        if response.status_code < 300:
            if revising:
                messages.success(request, f"Draft revision v{response.data['version']} is ready to edit.")
                return redirect(reverse(f"admin:web_{model._meta.model_name}_change", args=[response.data["id"]]))
            if task == "assign":
                if response.status_code == 200:
                    messages.info(request, "This technician is already assigned to this visit purpose.")
                elif m.JobAssignment.objects.filter(
                    pk=response.data["id"], previous_assignment__status=m.JobAssignment.Status.REASSIGNED,
                ).exists():
                    messages.success(request, "Technician reassigned successfully.")
                else:
                    messages.success(request, "Technician assigned successfully.")
                return redirect(reverse("admin:web_jobequipment_changelist"))
            message = (
                "Quotation issued and PDF generated."
                if task == "quotation-issue" else title + " completed."
            )
            pdf_url = operation_pdf_url(request.user, task, obj, response.data)
            if pdf_url:
                message = format_html('{} <a href="{}">Download PDF</a>', message, pdf_url)
            messages.success(request, message)
            if task in ("inspection-finalize", "invoice-import-quotation", "invoice-remove-quotation", "invoice-add-charges", "invoice-remove-charges") and record_url:
                return redirect(record_url)
            return redirect(reverse("admin:web_" + model._meta.model_name + "_changelist"))
        attach_operation_errors(form, response.data)
    evidence = []
    if task == "report-return":
        evidence = [
            (link("pdf", obj.source_document_id, "file"), "Original PDF"),
            (link("return", obj.pk, "signed_pdf"), "Returned signed PDF"),
            (link("return", obj.pk, "email_evidence"), "Original email"),
        ]
    return render(
        request,
        "admin/portal_operation.html",
        {
            **admin.site.each_context(request),
            "title": title,
            "object": obj,
            "record_label": staff_label(obj),
            "form": form,
            "evidence": evidence,
            "tablet": tablet,
            "visit_warnings": visit_warnings,
            "rental_lines": obj.items.select_related("item").order_by("item_id")
            if task == "rental-review" else None,
            "record_url": record_url,
            "task": task,
        },
    )
