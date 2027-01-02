from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo
from PIL import Image, UnidentifiedImageError
from django import forms
from django.utils import timezone
from .access import eligible_jobs
from .models import Expense, ExpenseCategory, Reimbursement, COST_FIELDS, WORKSHOP, plate_key

MAX_RECEIPT = 8 * 1024 * 1024
FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
}
VEHICLE = {
    ExpenseCategory.FUEL,
    ExpenseCategory.VEHICLE_MAINTENANCE,
    ExpenseCategory.VEHICLE_REPAIR,
}


class MultiInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultiFile(forms.FileField):
    def clean(self, data, initial=None):
        return [super(MultiFile, self).clean(f) for f in (data or [])]


def validate_file(upload):
    if upload.size > MAX_RECEIPT:
        raise forms.ValidationError("File exceeds 8 MB.")
    original = Path(upload.name).name[:150]
    digest = sha256(upload.read()).hexdigest()
    upload.seek(0)
    if upload.read(5) == b"%PDF-":
        from pypdf import PdfReader

        upload.seek(0)
        try:
            reader = PdfReader(upload, strict=True)
            if reader.is_encrypted or not 1 <= len(reader.pages) <= 100:
                raise ValueError()
        except Exception:
            raise forms.ValidationError("Use an unencrypted PDF with 1–100 pages.")
        extension, content_type = ".pdf", "application/pdf"
    else:
        upload.seek(0)
        try:
            with Image.open(upload) as image:
                fmt = image.format
                if fmt not in FORMATS or image.width * image.height > 25000000:
                    raise ValueError()
                image.verify()
            upload.seek(0)
            with Image.open(upload) as image:
                image.load()
        except (
            OSError,
            ValueError,
            UnidentifiedImageError,
            Image.DecompressionBombError,
        ):
            raise forms.ValidationError("Upload a valid JPEG, PNG, WebP or PDF.")
        extension, content_type = FORMATS[fmt]
    upload.seek(0)
    upload.name = "receipt" + extension
    return upload, digest, content_type, original


class ClaimForm(forms.ModelForm):
    receipt = MultiFile(
        required=False,
        widget=MultiInput(
            attrs={"accept": "image/jpeg,image/png,image/webp,application/pdf"}
        ),
    )
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    class Meta:
        model = Expense
        fields = (
            "category",
            "amount",
            "incurred_on",
            "description",
            "subcategory",
            "vehicle",
            "vehicle_number",
            "vendor",
            "litres",
            "odometer",
            *COST_FIELDS,
            "breakdown",
            "job_equipment",
            "funding",
            "payment_method",
            "reference",
            "missing_receipt_reason",
        )
        widgets = {
            "incurred_on": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "description": forms.Textarea(attrs={"rows": 3}),
            "missing_receipt_reason": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, user, existing_receipt=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["vehicle"].queryset = self.fields["vehicle"].queryset.filter(
            employee=user.employee, region=user.employee.region, state="active"
        )
        self.fields["subcategory"].queryset = self.fields[
            "subcategory"
        ].queryset.filter(region=user.employee.region)
        self.fields["incurred_on"].label = "Expense date"
        self.fields["description"].label = "Why did you spend this money?"
        self.fields["description"].help_text = (
            "Describe what you paid for and why it was needed. "
            "Example: Changed the engine oil in the assigned Hilux."
        )
        self.fields["subcategory"].label = "Expense subcategory (optional)"
        self.fields["vehicle"].label = "Registered vehicle"
        self.fields["vehicle"].help_text = (
            "Choose your assigned vehicle, or enter its plate below."
        )
        self.fields["litres"].label = "Fuel litres (optional)"
        self.fields["odometer"].label = "Odometer reading (optional)"
        self.fields["vehicle_number"].label = "Vehicle plate (if not in the list)"
        self.fields["vehicle_number"].help_text = (
            "Enter the plate only if the vehicle is not registered in the system."
        )
        self.fields["funding"].label = "Who paid?"
        self.fields["vendor"].label = "Shop, station or workshop"
        self.fields["job_equipment"].label = "Related service job (optional)"
        self.fields["reference"].label = "Payment or receipt reference (optional)"
        self.fields["breakdown"].label = "Extra cost details (optional)"
        self.fields["breakdown"].help_text = (
            "Add any useful details not already in your reason."
        )
        self.fields["missing_receipt_reason"].label = "Why is there no receipt?"
        self.fields["missing_receipt_reason"].help_text = (
            "Explain only if you do not have a receipt."
        )
        self.user = user
        self.existing_receipt = existing_receipt
        self.fields["job_equipment"].queryset = eligible_jobs(
            user, self.instance if self.instance.pk else None
        )
        self.fields["job_equipment"].required = False
        self.fields["incurred_on"].initial = region_today(user.employee.region)
        self.fields["receipt"].help_text = (
            "Choose up to 4 images or PDFs (8 MB each). If you cannot attach a receipt, explain why below."
        )

    def clean_receipt(self):
        uploads = self.cleaned_data["receipt"]
        if len(uploads) > 4:
            raise forms.ValidationError("Attach up to four files.")
        return [validate_file(f) for f in uploads]

    def clean(self):
        data = super().clean()
        if data.get("incurred_on") and data["incurred_on"] > region_today(
            self.user.employee.region
        ):
            self.add_error("incurred_on", "Expense date cannot be in the future.")
        from .models import Vehicle

        if not self.errors and any(data.get(k) is not None for k in COST_FIELDS):
            if data.get("category") not in WORKSHOP:
                raise forms.ValidationError("Only workshop expenses can include a cost breakdown.")
            for key in COST_FIELDS:
                data[key] = data[key] or Decimal("0.00")
            total = sum(data[k] for k in COST_FIELDS)
            if total != data.get("amount"):
                self.add_error("amount", f"Enter the workshop total of {total:.2f} or check the breakdown.")
        if data.get("vehicle_number"):
            data["vehicle_number"] = plate_key(data["vehicle_number"])
            if len(data["vehicle_number"]) > 60:
                self.add_error("vehicle_number", "The vehicle number is too long.")
        if data.get("vehicle"):
            data["vehicle_number"] = data["vehicle"].plate
        elif (
            data.get("vehicle_number")
            and Vehicle.objects.filter(
                region=self.user.employee.region,
                plate=data["vehicle_number"],
            ).exists()
        ):
            self.add_error("vehicle", "Select an active vehicle assigned to you.")
        if (
            data.get("category") in VEHICLE
            and not data.get("vehicle_number", "").strip()
        ):
            self.add_error("vehicle_number", "Enter the actual vehicle number.")
        has_receipt = bool(data.get("receipt") or self.existing_receipt)
        if not has_receipt and not data.get("missing_receipt_reason", "").strip():
            self.add_error(
                "missing_receipt_reason", "Attach a receipt or explain why unavailable."
            )
        if has_receipt and "missing_receipt_reason" in data:
            data["missing_receipt_reason"] = ""
        return data


class ReviewForm(forms.Form):
    decision = forms.ChoiceField(
        choices=[
            ("approved", "Approve"),
            ("correction", "Request correction"),
            ("rejected", "Reject"),
        ]
    )
    reason = forms.CharField(
        max_length=500, required=False, widget=forms.Textarea(attrs={"rows": 3})
    )

    def clean(self):
        data = super().clean()
        if data.get("decision") in ("correction", "rejected") and not data.get(
            "reason"
        ):
            self.add_error("reason", "A reason is required.")
        return data


class ReimbursementForm(forms.Form):
    amount = forms.DecimalField(
        min_value=Decimal("0.01"), max_digits=16, decimal_places=2
    )
    paid_on = forms.DateField(
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
    )
    payment_method = forms.ChoiceField(
        choices=[("", "Select payment method")] + [
            (method, label) for method, label in Reimbursement.Method.choices
            if method != Reimbursement.Method.LEGACY
        ],
    )
    reference = forms.CharField(
        max_length=100, required=False,
        label="Payment reference",
        help_text="For bank transfer or cheque, enter the actual transaction reference or cheque number. Cash references are generated automatically."
    )
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def clean(self):
        data = super().clean()
        method = data.get("payment_method")
        if method == Reimbursement.Method.CASH:
            data["reference"] = ""
        elif method in (Reimbursement.Method.BANK, Reimbursement.Method.CHEQUE) and not data.get("reference"):
            self.add_error("reference", "Enter the bank transaction reference or cheque number.")
        return data


def region_today(region):
    return timezone.localdate(timezone=ZoneInfo(region.timezone))
