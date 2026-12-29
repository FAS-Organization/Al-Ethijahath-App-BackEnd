from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("finance", "0004_alert_policy")]

    operations = [
        migrations.AddField(
            model_name="reimbursement",
            name="payment_method",
            field=models.CharField(
                choices=[
                    ("cash", "Cash in hand"),
                    ("bank_transfer", "Bank transfer"),
                    ("cheque", "Cheque"),
                    ("legacy", "Not recorded (previous payment)"),
                ],
                default="legacy",
                max_length=20,
            ),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="reimbursement",
            name="reference",
            field=models.CharField(db_index=True, max_length=100),
        ),
        migrations.CreateModel(
            name="CashReimbursementSequence",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("year", models.PositiveIntegerField()),
                ("next_number", models.PositiveBigIntegerField(default=1)),
                ("region", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="web.region")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("region", "year"), name="fin_cash_sequence_region_year"),
                    models.CheckConstraint(condition=models.Q(next_number__gte=1), name="fin_cash_sequence_positive"),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="reimbursement",
            constraint=models.UniqueConstraint(
                fields=("reference",), condition=models.Q(payment_method="cash"),
                name="fin_cash_reimburse_reference",
            ),
        ),
        migrations.AddConstraint(
            model_name="reimbursement",
            constraint=models.CheckConstraint(
                condition=models.Q(payment_method__in=["cash", "bank_transfer", "cheque", "legacy"]),
                name="fin_reimburse_method_valid",
            ),
        ),
    ]
