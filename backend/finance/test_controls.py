from datetime import timedelta
from django.test import TestCase, override_settings
from django.core.exceptions import ValidationError
from django.urls import reverse
from .test_workspace import Fixtures
from .controls import change_period, generate, reminders
from .models import Entry, Alert, Schedule, Proposal, SalaryRevision
from .forms import region_today


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Controls(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.month = region_today(self.r).replace(day=1)
        self.old = (self.month - timedelta(days=1)).replace(day=1)
        self.client.force_login(self.manager)

    def link(self, name, *args):
        return reverse("finance:" + name, args=[self.r.pk, *args])

    def test_close(self):
        x = self.create_entry(
            "overhead",
            "DEMO",
            supplier="Demo",
            category="Rent",
            amount=25,
            date=self.old,
        )
        with self.assertRaisesMessage(ValidationError, "Record payroll"):
            change_period(self.manager, self.r, self.old, True, "reviewed")
        from web.models import EmployeeProfile
        codes = EmployeeProfile.objects.filter(region=self.r, user__is_active=True).values_list(
            "employee_id", flat=True)
        ev = change_period(self.manager, self.r, self.old, True, "Before hiring", exemptions=codes)
        self.assertIn("Payroll exemptions", str(ev.report))
        self.create_entry("reverse", "LATE", False, source=x.pk)
        self.create_entry(
            "overhead",
            "BLOCKED",
            False,
            supplier="Demo",
            category="Rent",
            amount=25,
            date=self.old,
        )
        with self.assertRaises(ValidationError):
            change_period(self.manager, self.r, self.old, False, "change")
        change_period(
            self.global_manager, self.r, self.old, False, "approved correction"
        )
        self.create_entry("reverse", "CORRECT", source=x.pk)
        self.assertContains(
            self.client.get(reverse("finance:archive", args=[ev.pk])), "-25.00"
        )
        self.assertEqual(self.client.get(self.link("controls")).status_code, 200)

    def test_correct(self):
        self.job()
        x = self.create_entry(
            "payroll", "PAY", basic=500, date=self.month, employee=self.tech.employee.pk
        )
        self.create_entry("salary_paid", "CASH", source=x.pk, amount=350)
        self.create_entry(
            "labour", "WORK", source=x.pk, machine=self.machine.pk, amount=400
        )
        url = self.link("salary", x.pk)
        data = dict(
            basic=380,
            reason="change",
            version=0,
            confirm="on",
            token=self.client.get(url).context["form"]["token"].value(),
        )
        self.assertEqual(self.client.post(url, data).status_code, 200)
        data["basic"] = 600
        res = self.client.post(url, data)
        self.assertEqual(
            res.status_code,
            302,
            res.context["form"].errors if res.status_code == 200 else "",
        )
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(SalaryRevision.objects.count(), 1)
        self.assertEqual(self.summary()["Net profit"], -600)
        self.assertEqual(self.summary()["Operating costs"], 200)

    def test_recurring(self):
        x = self.create_entry(
            "overhead",
            "RENT",
            supplier="Demo",
            category="Rent",
            amount=25,
            date=self.old,
        )
        self.client.post(self.link("controls"), dict(action="start", key=x.pk))
        generate(self.r)
        generate(self.r)
        p = Proposal.objects.get()
        self.assertEqual(Entry.objects.count(), 1)
        url = self.link("proposal", p.pk)
        res = self.client.post(
            url,
            dict(
                reference="RENT2",
                description="Demo",
                supplier="Demo",
                category="Rent",
                amount=26,
                confirm="on",
                token=self.client.get(url).context["form"]["token"].value(),
            ),
        )
        self.assertEqual(
            res.status_code,
            302,
            res.context["form"].errors if res.status_code == 200 else "",
        )
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.summary()["Net profit"], -26)

    def test_reminders(self):
        reminders(self.r)
        n = Alert.objects.count()
        reminders(self.r)
        self.assertGreater(n, 0)
        self.assertEqual(Alert.objects.count(), n)
        self.assertFalse(
            Alert.objects.filter(recipient__in=[self.tech, self.other_manager]).exists()
        )

    def test_comparison(self):
        self.create_entry(
            "overhead", "DEMO", supplier="Demo", category="Rent", amount=25
        )
        url = self.link("compare")
        self.assertContains(self.client.get(url, {"category": "Rent"}), "-25.00")
        self.assertEqual(self.client.get(url, {"format": "xlsx"}).status_code, 200)
        self.client.force_login(self.other_manager)
        self.assertEqual(self.client.get(url, {"format": "xlsx"}).status_code, 404)

    def test_monthly_salary(self):
        salary = self.create_entry(
            "payroll", "MO", basic=500, date=self.old, employee=self.tech.employee.pk
        )
        self.client.post(self.link("controls"), dict(action="start", key=salary.pk))
        generate(self.r)
        url = self.link("proposal", Proposal.objects.get().pk)
        data = dict(
            reference="NEXT",
            description="Demo",
            basic=550,
            confirm="on",
            token=self.client.get(url).context["form"]["token"].value(),
        )
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.summary()["Net profit"], -550)

    def test_alert_policy(self):
        from . import tests as base

        self.client.post(
            self.link("controls"),
            dict(action="limits", claim_limit=100, vehicle_limit=110),
        )
        x = base.FinanceTests.claim(self, receipt=True)
        base.FinanceTests.decision(self, x, "approved")
        reminders(self.r)
        self.assertTrue(
            Alert.objects.filter(
                key__startswith="fleet-", recipient=self.manager
            ).exists()
        )
        self.assertTrue(
            Alert.objects.filter(
                key__startswith="high-", recipient=self.manager
            ).exists()
        )
        self.client.force_login(self.tech)
        self.assertNotContains(self.client.get(reverse("finance:alerts")), "exceeds")
