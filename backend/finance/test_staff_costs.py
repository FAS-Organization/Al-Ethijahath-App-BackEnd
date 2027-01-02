from decimal import Decimal
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from .models import Expense, Vehicle
from .test_reimbursements import ReimbursementFixtures


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StaffCosts(ReimbursementFixtures, TestCase):
    def test_itemized_once_and_snapshot(self):
        claim = self.approved_claim(category="vehicle_repair", vehicle_number=" ab 123 ",
                                    parts_cost="100", labour_cost="50")
        self.assertEqual(claim.vehicle_number, "AB123")
        self.assertEqual(claim.other_cost, 0)
        self.assertEqual(claim.events.latest("pk").snapshot["workshop"]["parts_cost"], "100.00")
        response = self.client.get(self.url("fleet", region_id=self.r.pk))
        self.assertEqual(response.context["vehicle_totals"][0][1]["total"], 150)
        self.assertContains(self.client.get(self.url("detail", pk=claim.pk)), "included in total")

    def test_invalid_breakdowns(self):
        self.client.force_login(self.tech)
        for category, parts in (("fuel", "150"), ("vehicle_repair", "149.99"),
                                ("vehicle_maintenance", "-1"), ("vehicle_repair", "150.001")):
            data = self.payload()
            data.update(category=category, parts_cost=parts)
            response = self.client.post(self.url("new"), data)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].errors)
        self.assertFalse(Expense.objects.exists())

    def test_legacy_and_database_guard(self):
        claim = self.approved_claim(category="vehicle_maintenance")
        self.assertFalse(claim.itemized)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Expense.objects.filter(pk=claim.pk).update(parts_cost=1)

    def test_vehicle_scope(self):
        self.approved_claim(vehicle_number="ABC", litres=50)
        self.approved_claim(user=self.other_tech, vehicle_number="abc")
        self.assertEqual(Expense.objects.get(employee=self.tech.employee).fuel_rate, 3)
        region = self.client.get(self.url("fleet", region_id=self.r.pk))
        self.assertEqual(region.context["vehicle_totals"][0][1]["fuel"], 300)
        self.client.force_login(self.tech)
        own = self.client.get(self.url("vehicles"))
        self.assertEqual(own.context["vehicle_totals"][0][1]["fuel"], 150)

    def test_duplicate_warning_and_filter(self):
        self.approved_claim()
        self.client.force_login(self.tech)
        self.client.post(self.url("new"), self.payload())
        url = self.url("detail", pk=Expense.objects.latest("pk").pk)
        self.assertNotContains(self.client.get(url), "Check for a duplicate")
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(url), "Check for a duplicate")
        for q, expected in (("FIN-T1", 1), ("demo-abc", 1), ("no-match", 0)):
            result = self.client.get(self.url("approvals"), {"q": q, "category": "fuel"})
            self.assertEqual(len(result.context["pagination"]), expected)

    def test_reimbursement_reference_and_balance(self):
        claim = self.approved_claim()
        self.submit(claim, method="bank_transfer", reference="BANK-1")
        self.submit(claim, method="bank_transfer", reference="bank-1")
        self.assertEqual(claim.reimbursements.count(), 1)
        response = self.client.get(self.url("detail", pk=claim.pk))
        self.assertEqual(response.context["reimburse"].initial["amount"], Decimal("100"))
        self.assertContains(self.client.get(self.url("approvals"), {"status": "all"}), "To reimburse")

    def test_self_reimbursement(self):
        claim = self.approved_claim()
        Expense.objects.filter(pk=claim.pk).update(employee=self.manager.employee)
        self.submit(claim)
        self.assertFalse(claim.reimbursements.exists())

    def test_plate_history(self):
        v = Vehicle.objects.create(region=self.r, employee=self.tech.employee, plate="ABC",
                                   details="Truck", ownership="company", state="active")
        self.approved_claim(vehicle=v.pk, vehicle_number="")
        self.client.post(self.url("manage_vehicle", region_id=self.r.pk, pk=v.pk), {
            "employee": self.tech.employee.pk, "plate": "ABC2", "details": "Truck",
            "ownership": "company", "state": "active",
        })
        v.refresh_from_db()
        self.assertEqual(v.plate, "ABC")

    def test_payroll_and_overhead_helpers(self):
        self.client.force_login(self.manager)
        for kind, marker in (("payroll", "salary-estimate"), ("overhead", "operating-categories")):
            result = self.client.get(self.url("create", region_id=self.r.pk, kind=kind))
            self.assertContains(result, marker)
        self.client.force_login(self.tech)
        result = self.client.get(self.url("create", region_id=self.r.pk, kind="payroll"))
        self.assertEqual(result.status_code, 403)

    def test_multiple_receipts_with_workshop_costs(self):
        claim = self.approved_claim(category="vehicle_maintenance", parts_cost="110.25",
                                    other_cost="39.75", receipt=[self.attach(), self.attach("blue")])
        self.assertEqual(claim.receipts.filter(current=True).count(), 2)
        self.assertEqual(claim.labour_cost, 0)
        self.assertEqual(claim.amount, 150)
