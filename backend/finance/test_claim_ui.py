"""Regression checks for the simpler expense form and manager's review list."""
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from web import models as m
from .forms import region_today
from .models import Category, Expense, ExpenseCategory, Vehicle
from . import services


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ClaimUITests(TestCase):
    def staff(self, name, group, region=None, global_scope=False):
        from django.contrib.auth.models import Group
        user = m.User.objects.create_user(
            name + "@example.test", "Test-only-42!",
            is_active=True, is_staff=True, account_status="active",
        )
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        m.EmployeeProfile.objects.create(
            user=user, employee_id=name, job_title=group,
            region=region, global_scope=global_scope,
        )
        return user

    def setUp(self):
        self.r = m.Region.objects.get_or_create(
            name="Riyadh", defaults={"code": "RYD", "currency": "SAR"}
        )[0]
        self.j = m.Region.objects.get_or_create(
            name="Jeddah", defaults={"code": "JED", "currency": "SAR"}
        )[0]
        self.t = self.staff("UI-T1", "Technician", self.r)
        self.t2 = self.staff("UI-T2", "Technician", self.j)
        self.m = self.staff("UI-M3", "Manager", self.r)
        self.m2 = self.staff("UI-M2", "Manager", self.j)
        self.global_manager = self.staff("UI-M1", "Manager", global_scope=True)
        self.vehicle = Vehicle.objects.create(
            region=self.r, employee=self.t.employee, plate="QA-UI-01",
            details="Toyota Hilux", ownership="personal", state="active",
        )
        self.subcategory = Category.objects.create(
            region=self.r, name="ENGINE OIL", actor=self.m,
        )

    def payload(self, **changes):
        data = dict(
            category="vehicle_maintenance", amount="120",
            incurred_on=region_today(self.r).isoformat(),
            description="Changed engine oil before customer site visit",
            funding="company", payment_method="card",
            missing_receipt_reason="Workshop did not supply a receipt",
            vehicle=str(self.vehicle.pk), subcategory=str(self.subcategory.pk),
            vendor="QA service centre", token=str(uuid4()),
        )
        data.update(changes)
        return data

    def create_claim(self):
        self.client.force_login(self.t)
        response = self.client.post(reverse("finance:new"), self.payload())
        self.assertEqual(response.status_code, 302)
        return Expense.objects.latest("pk")

    def test_form_contains_each_input_once_and_keeps_required_payment(self):
        self.client.force_login(self.t)
        response = self.client.get(reverse("finance:new"))
        self.assertContains(response, "finance/claim-form.js")
        self.assertContains(response, "Why did you spend this money?")
        self.assertContains(response, "Additional details (optional)")
        for name in response.context["form"].fields:
            self.assertContains(response, f'name="{name}"', count=1)
        self.assertContains(response, self.vehicle.plate)
        self.assertContains(response, self.subcategory.name)
        data = self.payload(payment_method="")
        response = self.client.post(reverse("finance:new"), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("payment_method", response.context["form"].errors)
        self.assertEqual(Expense.objects.count(), 0)

    def test_all_categories_accept_relevant_minimal_inputs(self):
        self.client.force_login(self.t)
        for category in ExpenseCategory.values:
            data = self.payload(category=category, vehicle="", subcategory="", vendor="")
            if category in {"fuel", "vehicle_maintenance", "vehicle_repair"}:
                data["vehicle"] = str(self.vehicle.pk)
            response = self.client.post(reverse("finance:new"), data)
            self.assertEqual(response.status_code, 302, category)
        self.assertEqual(Expense.objects.count(), len(ExpenseCategory.values))
        expense = Expense.objects.get(category="vehicle_maintenance")
        self.assertIsNone(expense.litres)
        self.assertEqual(expense.reference, "")
        self.assertEqual(expense.vehicle_number, self.vehicle.plate)

    def test_missing_plate_and_receipt_reason_still_block_submission(self):
        self.client.force_login(self.t)
        response = self.client.post(reverse("finance:new"), self.payload(
            vehicle="", vehicle_number="", missing_receipt_reason=""
        ))
        self.assertEqual(response.status_code, 200)
        self.assertIn("vehicle_number", response.context["form"].errors)
        self.assertIn("missing_receipt_reason", response.context["form"].errors)
        self.assertEqual(Expense.objects.count(), 0)

    def test_correction_displays_saved_optional_values(self):
        self.client.force_login(self.t)
        response = self.client.post(reverse("finance:new"), self.payload(
            reference="REF-KEEP", breakdown="Oil and filter", litres="4.5",
        ))
        self.assertEqual(response.status_code, 302)
        expense = Expense.objects.latest("pk")
        services.review_claim(self.m, expense.pk, "correction", "Confirm amount")
        response = self.client.get(reverse("finance:correct", kwargs={"pk": expense.pk}))
        self.assertContains(response, "REF-KEEP")
        self.assertContains(response, "Oil and filter")
        self.assertContains(response, 'data-field="litres"')
        self.assertContains(response, "Confirm amount")

    def test_manager_summary_contains_reason_and_context_with_scope(self):
        expense = self.create_claim()
        self.client.force_login(self.t2)
        response = self.client.post(reverse("finance:new"), self.payload(
            category="other", description="JEDDAH PRIVATE EXPENSE",
            vehicle="", subcategory="", vendor="",
        ))
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.m)
        url = reverse("finance:approvals")
        response = self.client.get(url)
        for value in (
            str(expense), "Changed engine oil before customer site visit",
            "ENGINE OIL", "Toyota Hilux", "QA service centre", "UI-T1",
            "Company funds", "Card", "Workshop did not supply a receipt",
            "SAR 120.00", "Pending approval", "Review expense",
        ):
            self.assertContains(response, value)
        self.assertNotContains(response, "JEDDAH PRIVATE EXPENSE")
        self.assertContains(self.client.get(reverse("finance:updates")), "Changed engine oil before customer site visit")
        self.assertNotContains(self.client.get(reverse("finance:updates")), "JEDDAH PRIVATE EXPENSE")
        self.client.force_login(self.m2)
        response = self.client.get(url)
        self.assertContains(response, "JEDDAH PRIVATE EXPENSE")
        self.assertNotContains(response, "Changed engine oil before customer site visit")
        self.client.force_login(self.global_manager)
        response = self.client.get(url)
        self.assertContains(response, "JEDDAH PRIVATE EXPENSE")
        self.assertContains(response, "Changed engine oil before customer site visit")
        self.client.force_login(self.t)
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.get(reverse("finance:my_expenses"))
        self.assertNotContains(response, "JEDDAH PRIVATE EXPENSE")
