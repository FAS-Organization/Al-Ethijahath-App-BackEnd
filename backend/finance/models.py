from decimal import Decimal
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from web.models import Currency, private_upload_path


class ExpenseCategory(models.TextChoices):
    FUEL = "fuel", "Fuel"
    VEHICLE_MAINTENANCE = "vehicle_maintenance", "Vehicle maintenance"
    VEHICLE_REPAIR = "vehicle_repair", "Vehicle repair"
    TRANSPORT = "transport", "Transportation / travel"
    PARKING = "parking", "Parking / tolls"
    PURCHASE = "purchase", "Job-related purchase"
    TOOLS = "tools", "Tools / consumables"
    ACCOMMODATION = "accommodation", "Accommodation"
    OTHER = "other", "Other authorized expense"


WORKSHOP = ("vehicle_maintenance", "vehicle_repair")
COST_FIELDS = ("parts_cost", "labour_cost", "other_cost")


def plate_key(value):
    return "".join(value.upper().split())


class Expense(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending approval"
        CORRECTION = "correction", "Correction requested"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    class Funding(models.TextChoices):
        PERSONAL = "personal", "Paid personally"
        COMPANY = "company", "Company funds"

    employee = models.ForeignKey("web.EmployeeProfile", on_delete=models.PROTECT)
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    currency = models.CharField(max_length=3, choices=Currency)
    category = models.CharField(max_length=24, choices=ExpenseCategory)
    amount = models.DecimalField(
        max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    incurred_on = models.DateField()
    description = models.CharField(max_length=500)
    vehicle_number = models.CharField(max_length=60, blank=True)
    vehicle = models.ForeignKey(
        "Vehicle", on_delete=models.PROTECT, null=True, blank=True
    )
    subcategory = models.ForeignKey(
        "Category", on_delete=models.PROTECT, null=True, blank=True
    )
    vendor = models.CharField(
        max_length=120, blank=True, verbose_name="Station or workshop"
    )
    litres = models.DecimalField(
        max_digits=9,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    parts_cost = models.DecimalField(
        max_digits=16, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    labour_cost = models.DecimalField(
        max_digits=16, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    other_cost = models.DecimalField(
        max_digits=16, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    odometer = models.PositiveIntegerField(null=True, blank=True)
    breakdown = models.CharField(
        max_length=250,
        blank=True,
        help_text="Fuel type or maintenance details, including parts, labour and other charges",
    )
    job_equipment = models.ForeignKey(
        "web.JobEquipment", on_delete=models.PROTECT, null=True, blank=True
    )
    funding = models.CharField(max_length=12, choices=Funding)
    payment_method = models.CharField(
        max_length=20,
        choices=[
            ("cash", "Cash"),
            ("card", "Card"),
            ("bank_transfer", "Bank transfer"),
            ("other", "Other"),
        ],
    )
    reference = models.CharField(max_length=100, blank=True)
    missing_receipt_reason = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=12, choices=Status, default=Status.PENDING)
    review_reason = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    submission_token = models.UUIDField(unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def itemized(self):
        return any(getattr(self, key) is not None for key in COST_FIELDS)

    @property
    def fuel_rate(self):
        if self.category == ExpenseCategory.FUEL and self.litres:
            return self.amount / self.litres
        return None

    class Meta:
        ordering = ["-created_at", "-pk"]
        permissions = [("submit_staff_expense", "Can submit own staff expenses")]
        constraints = [
            models.CheckConstraint(
                name="finance_workshop_total",
                condition=(
                    Q(parts_cost__isnull=True, labour_cost__isnull=True, other_cost__isnull=True)
                    | (
                        Q(category__in=WORKSHOP)
                        & Q(parts_cost__isnull=False, labour_cost__isnull=False, other_cost__isnull=False)
                        & Q(parts_cost__gte=0, labour_cost__gte=0, other_cost__gte=0)
                        & Q(amount=models.F("parts_cost") + models.F("labour_cost") + models.F("other_cost"))
                    )
                ),
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0), name="finance_expense_positive"
            ),
            models.CheckConstraint(
                condition=Q(
                    status="pending", reviewed_at__isnull=True, reviewed_by__isnull=True
                )
                | Q(
                    status__in=["correction", "approved", "rejected", "cancelled"],
                    reviewed_at__isnull=False,
                    reviewed_by__isnull=False,
                ),
                name="finance_expense_review_actor",
            ),
        ]
        indexes = [
            models.Index(
                fields=["region", "status", "incurred_on"],
                name="finance_exp_scope_date",
            )
        ]

    def __str__(self):
        return f"EXP-{self.pk}"


class Receipt(models.Model):
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name="receipts"
    )
    file = models.FileField(upload_to=private_upload_path)
    digest = models.CharField(max_length=64, unique=True)
    content_type = models.CharField(max_length=40)
    original_name = models.CharField(max_length=150)
    current = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ExpenseEvent(models.Model):
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name="events"
    )
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    action = models.CharField(max_length=30)
    snapshot = models.JSONField(default=dict)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]


class Reimbursement(models.Model):
    class Method(models.TextChoices):
        CASH = "cash", "Cash in hand"
        BANK = "bank_transfer", "Bank transfer"
        CHEQUE = "cheque", "Cheque"
        LEGACY = "legacy", "Not recorded (previous payment)"

    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name="reimbursements"
    )
    amount = models.DecimalField(
        max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    paid_on = models.DateField()
    payment_method = models.CharField(max_length=20, choices=Method.choices)
    reference = models.CharField(max_length=100, db_index=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    token = models.UUIDField(unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["paid_on", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0), name="finance_reimburse_positive"
            ),
            models.UniqueConstraint(
                fields=["expense", "reference"], name="finance_reimburse_reference"
            ),
            models.UniqueConstraint(
                fields=["reference"], condition=Q(payment_method="cash"),
                name="fin_cash_reimburse_reference",
            ),
            models.CheckConstraint(
                condition=Q(payment_method__in=["cash", "bank_transfer", "cheque", "legacy"]),
                name="fin_reimburse_method_valid",
            ),
        ]


class CashReimbursementSequence(models.Model):
    """A counter for the payment year in each region, not a Manager's account."""
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    year = models.PositiveIntegerField()
    next_number = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "year"], name="fin_cash_sequence_region_year"
            ),
            models.CheckConstraint(
                condition=Q(next_number__gte=1), name="fin_cash_sequence_positive"
            ),
        ]


def link(model):
    return models.ForeignKey(
        model, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )


class Vehicle(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    plate = models.CharField(max_length=60)
    details = models.CharField(max_length=180, help_text="Brand, model, type and fuel")
    ownership = models.CharField(
        max_length=12, choices=[("company", "Company"), ("personal", "Personal")]
    )
    employee = models.ForeignKey("web.EmployeeProfile", on_delete=models.PROTECT)
    state = models.CharField(
        max_length=10,
        choices=[
            ("pending", "Pending"),
            ("active", "Active"),
            ("inactive", "Inactive"),
        ],
        default="pending",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "plate"], name="fin_vehicle_plate"
            )
        ]

    def __str__(self):
        return f"{self.plate} · {self.details}"


class VehicleHistory(models.Model):
    vehicle = models.ForeignKey(Vehicle, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded = models.DateTimeField(auto_now_add=True)
    snapshot = models.JSONField()


class Category(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    name = models.CharField(max_length=80)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "name"], name="fin_category_region"
            )
        ]

    def __str__(self):
        return self.name


KINDS = {
    "purchase": "Supplier purchase",
    "use": "Consume materials",
    "payroll": "Salary month",
    "labour": "Allocate salary",
    "salary_paid": "Salary payment",
    "direct": "Direct cost",
    "overhead": "Operating expense",
    "capital": "Capital purchase",
    "other": "Other expense / tax",
    "income": "Other income",
    "earned": "Recognize invoice revenue",
    "terms": "AMC / rental terms",
    "reverse": "Reverse entry",
}


class Entry(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    currency = models.CharField(max_length=3, choices=Currency)
    kind = models.CharField(max_length=20, choices=KINDS)
    date = models.DateField()
    reference = models.CharField(max_length=90)
    description = models.CharField(max_length=300)
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    employee = link("web.EmployeeProfile")
    machine = link("web.JobEquipment")
    contract = link("web.AMCContract")
    rental = link("web.RentalOrderLine")
    invoice = link("web.Invoice")
    quote_line = link("web.QuotationLine")
    source = link("self")
    details = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    token = models.UUIDField(unique=True)
    evidence = models.FileField(upload_to=private_upload_path, blank=True)
    digest = models.CharField(max_length=64, null=True, blank=True, unique=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "reference"], name="fin_unique_posting_ref"
            ),
            models.UniqueConstraint(
                fields=["employee", "date"],
                condition=Q(kind="payroll"),
                name="fin_pay_month",
            ),
            models.UniqueConstraint(
                fields=["source"], condition=Q(kind="reverse"), name="fin_reversed_once"
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0), name="fin_positive_posting"
            ),
        ]
        indexes = [
            models.Index(
                fields=["region", "currency", "date"], name="fin_reporting_period"
            )
        ]

    def __str__(self):
        return f"{self.reference} · {self.date} · {self.description} · {self.currency} {self.amount}"


class ReviewSnapshot(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    currency = models.CharField(max_length=3, choices=Currency)
    month = models.DateField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    report = models.JSONField()
    reason = models.CharField(max_length=300)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["region", "currency", "month"], name="fin_review_month"
            )
        ]


class PeriodEvent(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    month = models.DateField()
    closed = models.BooleanField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=300)
    recorded = models.DateTimeField(auto_now_add=True)
    report = models.JSONField(default=dict)


class SalaryRevision(models.Model):
    salary = models.ForeignKey(Entry, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=300)
    recorded = models.DateTimeField(auto_now_add=True)
    before = models.JSONField()
    after = models.JSONField()


class Schedule(models.Model):
    template = models.OneToOneField(Entry, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    next_month = models.DateField()
    stopped = models.DateTimeField(null=True)
    stopped_by = link(settings.AUTH_USER_MODEL)


class Proposal(models.Model):
    schedule = models.ForeignKey(Schedule, on_delete=models.PROTECT)
    month = models.DateField()
    posted = models.OneToOneField(Entry, null=True, on_delete=models.PROTECT)
    skipped_by = link(settings.AUTH_USER_MODEL)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["schedule", "month"], name="finance_schedule_month"
            )
        ]


class Alert(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=150)
    manager = models.BooleanField()
    text = models.CharField(max_length=450)
    created = models.DateTimeField(auto_now_add=True)
    read = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["recipient", "key"], name="finance_notice_key"
            )
        ]


class AlertPolicy(models.Model):
    region = models.ForeignKey("web.Region", on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)
    claim_limit = models.DecimalField(
        max_digits=16, decimal_places=2, validators=[MinValueValidator(0)]
    )
    vehicle_limit = models.DecimalField(
        max_digits=16, decimal_places=2, validators=[MinValueValidator(0)]
    )


class CreditTaxReview(models.Model):
    """Append-only finance classification. Original customer credit stays intact."""
    credit = models.ForeignKey("web.CreditNote", on_delete=models.PROTECT)
    tax = models.DecimalField(max_digits=16, decimal_places=2)
    reason = models.CharField(max_length=300)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(tax__gte=0), name="finance_credit_tax_nonnegative")
        ]
