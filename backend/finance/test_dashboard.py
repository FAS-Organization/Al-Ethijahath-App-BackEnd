from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.test import TestCase, override_settings
from openpyxl import load_workbook

from .dashboard import dashboard, periods
from .forms import region_today
from .models import PeriodEvent, ReviewSnapshot
from .test_workspace import Fixtures


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DashboardTests(Fixtures, TestCase):
    def report_url(self):
        self.client.force_login(self.manager)
        return self.url("report", region_id=self.r.pk)

    def test_ranges(self):
        self.assertEqual(periods(date(2028, 3, 3))[1][2], date(2028, 2, 29))
        self.assertEqual(periods(date(2027, 1, 1))[1][1], date(2026, 12, 1))
        self.assertEqual(periods(date(2027, 11, 5))[2][1], date(2027, 10, 1))
        path = self.report_url()
        self.assertContains(self.client.get(path), "No costs recorded")
        response = self.client.get(path, {"end": "2026-12-31"})
        self.assertTrue(response.context["form"].errors)
        self.assertNotContains(response, "Download Excel")

    def test_statement_and_workbook(self):
        self.create_entry("overhead", "OFFICE", amount="123.45", category="Rent", supplier="Demo")
        path = self.report_url()
        response = self.client.get(path)
        self.assertContains(response, "Repeat monthly")
        self.assertContains(response, "Compare periods")
        self.assertEqual(response.context["dashboard"]["net"], Decimal("-123.45"))
        self.assertEqual(response.context["dashboard"]["paid"], 0)
        book = load_workbook(BytesIO(self.client.get(path, {"format": "xlsx"}).content))
        self.assertEqual(book["Costs by category"]["C4"].value, 123.45)
        self.assertEqual(book["Costs by category"].auto_filter.ref, "A3:C4")

    def test_saved_report_and_archive_do_not_use_live_costs(self):
        end = region_today(self.r).replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        self.create_entry("overhead", "OFFICE", amount=100, date=end, category="Rent", supplier="Demo")
        url = self.report_url() + f"?start={start}&end={end}"
        self.client.post(url, {"reason": "Review"})
        review = ReviewSnapshot.objects.get()
        event = PeriodEvent.objects.create(region=self.r, month=start, closed=True, actor=self.manager,
                                           reason="Test archive", report=review.report)
        for kind, obj in (("snapshot", review), ("archive", event)):
            self.client.force_login(self.manager)
            path = self.url(kind, pk=obj.pk)
            response = self.client.get(path)
            self.assertContains(response, "Return to live report")
            self.assertNotContains(response, "Save snapshot")
            self.assertEqual(response.context["dashboard"]["costs"], [["Operating", "Rent", 100]])
            self.client.force_login(self.tech)
            self.assertEqual(self.client.get(path).status_code, 403)
            self.client.force_login(self.other_manager)
            self.assertEqual(self.client.get(path, {"format": "xlsx"}).status_code, 404)

    def test_costs_and_cash_from_saved_strings(self):
        view = dashboard({"summary": [["Net profit", "-10.00"]], "tables": [
            ["Activity", [], [
                ["", "", "Salary", "Operating", "100", ""],
                ["", "", "Allocation", "Operating", "-20", ""],
                ["", "", "Labour", "Direct", "20", ""],
                ["", "", "Fee", "Other costs", "10", ""],
                ["", "", "Payment", "Memo", "999", ""],
            ]],
            ["Payments received", [], [["", "", "", "", "89.50"]]],
        ]})
        self.assertEqual(sum(r[2] for r in view["costs"]), 110)
        self.assertEqual(view["paid"], Decimal("89.50"))

    def test_existing_schedule_is_not_offered_again(self):
        item = self.create_entry("overhead", "RECUR", amount=90, category="Rent", supplier="Demo")
        path = self.report_url()
        self.client.post(self.url("controls", region_id=self.r.pk), {"action": "start", "key": item.pk})
        result = self.client.get(path)
        self.assertContains(result, "Scheduled ·")
        self.assertNotContains(result, "Repeat monthly")
