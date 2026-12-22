from django.db import migrations
from django.db.models import OuterRef, Subquery


def link_types(apps, schema_editor):
    alias = schema_editor.connection.alias
    equipment = apps.get_model("web", "Equipment").objects.using(alias)
    types = apps.get_model("web", "EquipmentType").objects.using(alias)
    catalog = {name.lower(): pk for pk, name in types.values_list("pk", "name")}
    saved_names = list(
        equipment.order_by("legacy_equipment_type")
        .values_list("legacy_equipment_type", flat=True)
        .distinct()
    )
    for saved_name in saved_names:
        name = " ".join((saved_name or "").split()) or "Unspecified"
        if name.lower() in {"forklift", "fork lift"}:
            name = "Forklift"
        key = name.lower()
        if key not in catalog:
            catalog[key] = types.create(name=name).pk
        equipment.filter(legacy_equipment_type=saved_name).update(equipment_type_id=catalog[key])


def restore_text(apps, schema_editor):
    alias = schema_editor.connection.alias
    equipment = apps.get_model("web", "Equipment").objects.using(alias)
    types = apps.get_model("web", "EquipmentType").objects.using(alias)
    # Existing records retain their exact spelling. Copy names only for newer records.
    type_name = types.filter(pk=OuterRef("equipment_type_id")).values("name")
    equipment.filter(legacy_equipment_type__isnull=True, equipment_type__isnull=False).update(
        legacy_equipment_type=Subquery(type_name)
    )


class Migration(migrations.Migration):
    dependencies = [("web", "0010_equipment_type_catalog")]
    operations = [migrations.RunPython(link_types, restore_text)]
