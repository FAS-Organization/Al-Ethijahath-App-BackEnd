"""The overview must use the same P&L as regional reports and exports."""

from datetime import timedelta
from decimal import Decimal as D
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone

from web import models as w
from . import tests as base
from .forms import region_today
from .models import Entry
from .statements import statement
from .test_workspace import Fixtures


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OverviewProfitTests(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.job()
        self.today = region_today(self.r)
        self.start = self.today.replace(day=1)

    def overview(self, user=None, **params):
        self.client.force_login(user or self.manager)
        return self.client.get(self.url("overview"), {
            "start": self.start, "end": self.today, **params,
        })

    def assert_matches_statement(self, row, region=None, start=None, end=None, user=None):
        full = dict(statement(
            user or self.manager, region or self.r,
            start or self.start, end or self.today,
        )["summary"])
        for field, label in {
            "revenue": "Recognized revenue", "direct": "Direct costs",
            "operating": "Operating costs", "other_costs": "Other costs",
            "other_income": "Other income", "net": "Net profit",
        }.items():
            self.assertEqual(row[field], full[label], field)
        self.assertEqual(row["total_costs"],
                         full["Direct costs"] + full["Operating costs"] + full["Other costs"])

    def test_recognized_costs_and_profit_not_billing_or_cash(self):
        claim = base.FinanceTests.claim(self, receipt=True)
        self.assertEqual(base.FinanceTests.decision(self, claim, "approved").status_code, 302)
        w.Payment.objects.create(invoice=self.invoice, amount=300, paid_at=timezone.now(), method="cash")
        purchase = self.create_entry("purchase", "HOSE", quantity=3, unit_cost=100,
                                     freight=6, supplier="QA", exception="Test proof")
        self.create_entry("use", "USE", source=purchase.pk, quantity=2, machine=self.machine.pk)
        self.create_entry("direct", "DIRECT", amount=80, machine=self.machine.pk, supplier="QA")
        self.create_entry("overhead", "RENT", amount=400, category="Rent", supplier="QA")
        self.create_entry("capital", "ASSET", amount=1000, supplier="QA")
        self.create_entry("other", "BANK", amount=25, category="Bank charge", supplier="QA")
        self.create_entry("income", "INCOME", amount=10, category="Other")
        salary = self.create_entry("payroll", "SALARY", employee=self.tech.employee.pk,
                                   date=self.start, basic=1000, deductions=100, employer=50)
        self.create_entry("labour", "ALLOCATE", source=salary.pk, machine=self.machine.pk, amount=300)
        self.create_entry("salary_paid", "PAY", source=salary.pk, amount=900)
        res = self.overview()
        row = res.context["profit_rows"][0]
        self.assertEqual(row["revenue"], D("0"))
        self.assertEqual(res.context["rows"][0]["collected"], D("300"))
        self.assertEqual(row["direct"], D("584"))
        self.assertEqual(row["operating"], D("1300"))
        self.assertEqual(row["total_costs"], D("1909"))
        self.assertEqual(row["net"], D("-1899"))
        self.assertEqual(row["result"], "loss")
        self.assertContains(res, "Net loss")
        self.assertContains(res, "SAR -1,899.00")
        self.assert_matches_statement(row)
        self.create_entry("earned", "CUSTOMER-REVENUE", invoice=self.invoice.pk, amount=1000)
        w.CreditNote.objects.create(invoice=self.invoice, number="CREDIT", reason="QA", amount=50)
        row = self.overview().context["profit_rows"][0]
        self.assertEqual(row["revenue"], D("950"))
        self.assertEqual(row["net"], D("-949"))
        self.assert_matches_statement(row)
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="void")
        row = self.overview().context["profit_rows"][0]
        self.assertEqual(row["revenue"], D("0"))
        self.assert_matches_statement(row)

    def test_date_filters_credit_cap_and_reversal(self):
        old = self.today - timedelta(days=2)
        w.Invoice.objects.filter(pk=self.invoice.pk).update(issue_date=old)
        self.create_entry("earned", "OLD", invoice=self.invoice.pk, amount=600, date=old)
        self.create_entry("earned", "NEW", invoice=self.invoice.pk, amount=400)
        w.CreditNote.objects.create(invoice=self.invoice, number="LATER-CREDIT", reason="QA", amount=100)
        expense = self.create_entry("overhead", "OLD-RENT", amount=200, date=old, category="Rent", supplier="QA")
        self.create_entry("reverse", "REVERSED", source=expense.pk)
        res = self.overview(start=old, end=old)
        row = res.context["profit_rows"][0]
        self.assertEqual(row["revenue"], D("600"))
        self.assertEqual(row["total_costs"], D("0"))
        self.assert_matches_statement(row, start=old, end=old)
        res = self.overview(start=self.today)
        row = res.context["profit_rows"][0]
        self.assertEqual(row["revenue"], D("300"))
        self.assertEqual(row["net"], D("300"))
        self.assertEqual(row["result"], "profit")
        self.assertContains(res, "fin-result-profit")
        self.assertContains(res, self.url("report", region_id=self.r.pk) +
                            f"?start={self.today}&amp;end={self.today}")
        self.assert_matches_statement(row, start=self.today)
        invalid = self.overview(start=self.today + timedelta(days=1))
        self.assertEqual(invalid.context["profit_rows"], [])
        long_range = self.overview(start=self.today - timedelta(days=800))
        self.assertTrue(long_range.context["form"].is_valid())
        self.assertEqual(long_range.context["profit_query"], "")
        self.assertContains(long_range, "Detailed reports support up to two years.")

    def add_other_region_cost(self, region, ref, amount):
        # Seed regional records only; use the real region/currency scope in the view.
        return Entry.objects.create(
            region=region, currency=region.currency, kind="overhead",
            date=self.today, amount=amount, reference=ref, description=ref,
            actor=self.global_manager, token=uuid4(),
        )

    def test_regional_scope_global_totals_and_currency_separation(self):
        uae = w.Region.objects.create(name="QA UAE", code="QAUAE", currency="AED", timezone="Asia/Dubai")
        self.create_entry("income", "RYD-INCOME", amount=400, category="QA")
        self.add_other_region_cost(self.j, "JED-PRIVATE", 37)
        self.add_other_region_cost(uae, "UAE-PRIVATE", 88)
        riyadh = self.overview()
        row = riyadh.context["profit_rows"][0]
        self.assertEqual(row["net"], D("400"))
        self.assertEqual([r.pk for r in row["regions"]], [self.r.pk])
        self.assertNotContains(riyadh, "QA UAE")
        self.assertEqual(self.overview(self.other_manager).context["profit_rows"][0]["net"], D("-37"))
        blocked = self.overview(region=self.j.pk)
        self.assertFalse(blocked.context["form"].is_valid())
        self.assertEqual(blocked.context["profit_rows"], [])
        self.assertNotContains(blocked, "Profit &amp; loss summary")
        global_rows = {row["currency"]: row for row in self.overview(self.global_manager).context["profit_rows"]}
        self.assertEqual(global_rows["SAR"]["net"], D("363"))
        self.assertEqual(global_rows["AED"]["net"], D("-88"))
        selected = self.overview(self.global_manager, region=self.j.pk).context["profit_rows"]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["net"], D("-37"))
        self.assert_matches_statement(selected[0], region=self.j, user=self.global_manager)
        for user in (self.tech, self.other_tech, self.admin_user):
            self.assertEqual(self.overview(user).status_code, 403)
        self.assertEqual(self.overview(self.customer).status_code, 302)

    def test_zero_activity_is_not_billed_revenue(self):
        res = self.overview()
        row = res.context["profit_rows"][0]
        self.assertEqual(row["net"], D("0"))
        self.assertEqual(row["revenue"], D("0"))
        self.assertEqual(row["result"], "even")
        self.assertEqual(res.context["rows"][0]["billed"], D("1150"))
        self.assertContains(res, "No recognized activity yet")
        self.assertContains(res, "Provisional until all revenue and costs are recorded.")
        self.assertContains(res, "Transaction details")
