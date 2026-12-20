from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


def restore_latest_schema():
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


class RegionalUpgradeTests(TransactionTestCase):
    def test_existing_accounts_are_preserved_and_ambiguous_regions_require_review(self):
        start = [("web", "0004_alter_customersite_address")]
        latest = [("web", "0008_publication_templates")]
        executor = MigrationExecutor(connection)
        executor.migrate(start)
        self.addCleanup(restore_latest_schema)
        apps = executor.loader.project_state(start).apps
        Region = apps.get_model("web", "Region")
        User = apps.get_model("web", "User")
        Company = apps.get_model("web", "CustomerCompany")
        Site = apps.get_model("web", "CustomerSite")
        old_regions = [
            Region.objects.get_or_create(
                code=code, defaults={"name": name, "timezone": "Asia/Riyadh", "currency": "SAR"}
            )[0]
            for name, code in [("Riyadh", "RYD"), ("Jeddah", "JED")]
        ]
        accounts = []
        for i, region_list in enumerate([[old_regions[0]], [old_regions[1]], old_regions, []]):
            owner = User.objects.create(email=f"legacy{i}@example.com")
            company = Company.objects.create(
                account_holder=owner,
                name="Same company name",
                contact_name="Owner",
                contact_email=owner.email,
            )
            for region in region_list:
                Site.objects.create(
                    company=company, region=region, name="Branch", address="Warehouse"
                )
            accounts.append(company.pk)
        executor = MigrationExecutor(connection)
        executor.migrate(latest)
        Company = executor.loader.project_state(latest).apps.get_model("web", "CustomerCompany")
        self.assertEqual(
            [Company.objects.get(pk=k).region_id for k in accounts],
            [old_regions[0].pk, old_regions[1].pk, None, None],
        )
        self.assertEqual(Company.objects.filter(pk__in=accounts).count(), 4)


class EquipmentTypeUpgradeTests(TransactionTestCase):
    def test_catalog_preserves_equipment_links_and_original_values_for_rollback(self):
        start = [("web", "0009_validate_appointment_actual_times")]
        target = [("web", "0012_require_equipment_type")]
        executor = MigrationExecutor(connection)
        executor.migrate(start)
        self.addCleanup(restore_latest_schema)

        old = executor.loader.project_state(start).apps
        region, _ = old.get_model("web", "Region").objects.get_or_create(
            code="RYD",
            defaults={
                "name": "Riyadh",
                "timezone": "Asia/Riyadh",
                "currency": "SAR",
            },
        )
        owner = old.get_model("web", "User").objects.create(email="owner@example.com")
        company = old.get_model("web", "CustomerCompany").objects.create(
            account_holder=owner, region=region, name="Warehouse operator"
        )
        site = old.get_model("web", "CustomerSite").objects.create(
            company=company, region=region, name="Warehouse"
        )
        old_equipment = old.get_model("web", "Equipment")
        first = old_equipment.objects.create(
            company=company, current_site=site, equipment_type="Forklift"
        )
        second = old_equipment.objects.create(
            company=company, current_site=site, equipment_type="Fork Lift"
        )
        job = old.get_model("web", "ServiceJob").objects.create(
            company=company, site=site, region=region
        )
        machine = old.get_model("web", "JobEquipment").objects.create(
            job=job, equipment=first, suffix="A", equipment_snapshot={"equipment_type": "Fork Lift"}
        )

        executor = MigrationExecutor(connection)
        executor.migrate(target)
        new = executor.loader.project_state(target).apps
        types = new.get_model("web", "EquipmentType")
        equipment = new.get_model("web", "Equipment")
        forklift = types.objects.get(name="Forklift")
        self.assertEqual(types.objects.count(), 1)
        self.assertEqual(
            list(equipment.objects.order_by("pk").values_list("pk", "equipment_type_id")),
            [(first.pk, forklift.pk), (second.pk, forklift.pk)],
        )
        linked = new.get_model("web", "JobEquipment").objects.get(pk=machine.pk)
        self.assertEqual(linked.equipment_id, first.pk)
        self.assertEqual(linked.equipment_snapshot, {"equipment_type": "Fork Lift"})
        added = equipment.objects.create(
            company_id=company.pk, current_site_id=site.pk, equipment_type=forklift
        )

        MigrationExecutor(connection).migrate(start)
        self.assertEqual(
            list(old_equipment.objects.order_by("pk").values_list("pk", "equipment_type")),
            [(first.pk, "Forklift"), (second.pk, "Fork Lift"), (added.pk, "Forklift")],
        )
