from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [("web", "0009_validate_appointment_actual_times")]

    operations = [
        migrations.CreateModel(
            name="EquipmentType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=100)),
            ],
            options={
                "ordering": ["name"],
                "constraints": [
                    models.UniqueConstraint(Lower("name"), name="unique_equipment_type_name")
                ],
            },
        ),
        migrations.RenameField("equipment", "equipment_type", "legacy_equipment_type"),
        migrations.AlterField(
            "equipment",
            "legacy_equipment_type",
            models.CharField(max_length=100, null=True, editable=False),
        ),
        migrations.AddField(
            "equipment",
            "equipment_type",
            models.ForeignKey(
                "web.equipmenttype", on_delete=models.PROTECT, related_name="equipment", null=True
            ),
        ),
    ]
