from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("web", "0011_link_existing_equipment_types")]

    operations = [
        migrations.AlterField(
            "equipment",
            "equipment_type",
            models.ForeignKey(
                "web.equipmenttype", on_delete=models.PROTECT, related_name="equipment"
            ),
        ),
    ]
