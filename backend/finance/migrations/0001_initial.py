from decimal import Decimal
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import migrations, models
import django.db.models.deletion
import web.models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("web", "0019_rental_returns"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="Expense",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("currency", models.CharField(choices=[("SAR", "Saudi riyal"), ("AED", "UAE dirham"), ("QAR", "Qatari riyal")], max_length=3)),
                ("category", models.CharField(choices=[
                    ("fuel", "Fuel"), ("vehicle_maintenance", "Vehicle maintenance"),
                    ("vehicle_repair", "Vehicle repair"), ("transport", "Transportation / travel"),
                    ("parking", "Parking / tolls"), ("purchase", "Job-related purchase"),
                    ("tools", "Tools / consumables"), ("accommodation", "Accommodation"),
                    ("other", "Other authorized expense")], max_length=24)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=16, validators=[MinValueValidator(Decimal("0.01"))])),
                ("incurred_on", models.DateField()),
                ("description", models.CharField(max_length=500)),
                ("vehicle_number", models.CharField(blank=True, max_length=60)),
                ("funding", models.CharField(choices=[("personal", "Paid personally"), ("company", "Company funds")], max_length=12)),
                ("payment_method", models.CharField(choices=[("cash", "Cash"), ("card", "Card"), ("bank_transfer", "Bank transfer"), ("other", "Other")], max_length=20)),
                ("reference", models.CharField(blank=True, max_length=100)),
                ("missing_receipt_reason", models.CharField(blank=True, max_length=500)),
                ("status", models.CharField(choices=[("pending", "Pending approval"), ("correction", "Correction requested"), ("approved", "Approved"), ("rejected", "Rejected"), ("cancelled", "Cancelled")], default="pending", max_length=12)),
                ("review_reason", models.CharField(blank=True, max_length=500)),
                ("reviewed_at", models.DateTimeField(blank=True, null=True)),
                ("submission_token", models.UUIDField(editable=False, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("employee", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="web.employeeprofile")),
                ("region", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="web.region")),
                ("job_equipment", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to="web.jobequipment")),
                ("reviewed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at", "-pk"], "permissions": [("submit_staff_expense", "Can submit own staff expenses")],
                     "indexes": [models.Index(fields=["region", "status", "incurred_on"], name="finance_exp_scope_date")],
                     "constraints": [
                         models.CheckConstraint(condition=models.Q(amount__gt=0), name="finance_expense_positive"),
                         models.CheckConstraint(condition=models.Q(status="pending", reviewed_at__isnull=True, reviewed_by__isnull=True)
                           | models.Q(status__in=["correction", "approved", "rejected", "cancelled"], reviewed_at__isnull=False, reviewed_by__isnull=False),
                           name="finance_expense_review_actor"),
                     ]},
        ),
        migrations.CreateModel(
            name="Receipt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("file", models.FileField(upload_to=web.models.private_upload_path)),
                ("digest", models.CharField(max_length=64, unique=True)),
                ("content_type", models.CharField(max_length=40)),
                ("original_name", models.CharField(max_length=150)),
                ("current", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expense", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="receipts", to="finance.expense")),
            ],
            options={"constraints": [models.UniqueConstraint(condition=models.Q(current=True), fields=("expense",), name="finance_one_current_receipt")]},
        ),
        migrations.CreateModel(
            name="ExpenseEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(max_length=30)),
                ("snapshot", models.JSONField(default=dict)),
                ("reason", models.CharField(blank=True, max_length=500)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expense", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="events", to="finance.expense")),
                ("actor", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["created_at", "pk"]},
        ),
        migrations.CreateModel(
            name="Reimbursement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=16, validators=[MinValueValidator(Decimal("0.01"))])),
                ("paid_on", models.DateField()),
                ("reference", models.CharField(max_length=100)),
                ("token", models.UUIDField(editable=False, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expense", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="reimbursements", to="finance.expense")),
                ("recorded_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["paid_on", "pk"], "constraints": [
                models.CheckConstraint(condition=models.Q(amount__gt=0), name="finance_reimburse_positive"),
                models.UniqueConstraint(fields=("expense", "reference"), name="finance_reimburse_reference"),
            ]},
        ),
    ]
