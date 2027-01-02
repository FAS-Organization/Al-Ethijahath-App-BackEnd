from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from web import models as w
from . import test_service_automation as service
from .models import CreditTaxReview, Entry
from .statements import statement
from .test_workspace import Fixtures


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Accuracy(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.job()
        self.today = self.invoice.issue_date
        self.month = self.today.replace(day=1)
        self.complete(self.machine)
        self.line = w.InvoiceLine.objects.create(invoice=self.invoice, job_equipment=self.machine,
            category="service", description="Visit", quantity=1, unit_price=1000, line_total=1000)

    run_auto = service.ServiceAutomationTests.run_auto

    def complete(self, unit):
        unit.status = "completed"
        unit.save(update_fields=["status"])
        return w.JobCompletionCard.objects.create(job_equipment=unit, technician=self.tech.employee,
            completed_at=timezone.now(), status="approved", finalized_at=timezone.now(),
            work_summary="Visit", final_condition="OK")

    def second(self):
        other = w.Equipment.objects.create(company=self.company, current_site=self.service.site,
                                           equipment_type=self.machine.equipment.equipment_type)
        return w.JobEquipment.objects.create(job=self.service, equipment=other, suffix="B")

    def credit(self, value=115):
        return w.CreditNote.objects.create(invoice=self.invoice, amount=value, reason="QA",
                                           number=f"CR-{value}")

    def test_credit_review_and_permissions(self):
        self.run_auto()
        c = self.credit()
        url = reverse("finance:controls", args=[self.r.pk])
        data = dict(action="credit-tax", key=c.pk, reason="Document", tax="15.00", previous=0)
        for u in [self.other_manager, self.tech]:
            self.client.force_login(u)
            self.client.post(url, data)
        self.assertFalse(CreditTaxReview.objects.exists())
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(url), "awaiting review")
        self.client.post(url, dict(data, tax="116"))
        self.assertFalse(CreditTaxReview.objects.exists())
        self.client.post(url, data)
        self.client.post(url, data)
        self.assertEqual(CreditTaxReview.objects.count(), 1)
        self.assertEqual(self.summary()["Recognized revenue"], 900)
        self.client.post(url, dict(data, key=self.credit(200).pk, tax="140"))
        self.assertEqual(CreditTaxReview.objects.count(), 1)

    def test_pending_credit_blocks_new_revenue(self):
        self.credit()
        self.assertIn("VAT", str(self.run_auto()))
        self.assertFalse(Entry.objects.exists())

    def test_amc_needs_card_and_invoice(self):
        contract = w.AMCContract.objects.create(company=self.company, contract_number="CONTRACT",
            status="active", start_date=self.today, end_date=self.today+timedelta(days=30))
        cov = w.AMCEquipmentCoverage.objects.create(equipment=self.machine.equipment,
            contract=contract, internal_reference="QA", start_date=self.today, end_date=contract.end_date)
        w.JobEquipment.objects.filter(pk=self.machine.pk).update(amc_coverage=cov)
        w.ServiceJob.objects.filter(pk=self.service.pk).update(job_type="amc")
        w.JobCompletionCard.objects.update(status="draft")
        self.run_auto()
        self.create_entry("earned", "BLOCKED", False, invoice=self.invoice.pk,
                          machine=self.machine.pk, amount=20)
        w.JobCompletionCard.objects.update(status="approved")
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="draft", issued_at=None, number=None)
        self.run_auto()
        self.assertFalse(Entry.objects.exists())
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="issued", issued_at=timezone.now(), number="INV")
        self.run_auto()
        self.run_auto()
        self.assertEqual(Entry.objects.get().contract, contract)
        self.assertEqual(self.summary()["Recognized revenue"], 1000)

    def test_wrong_unit_and_discount_split(self):
        second = self.second()
        self.create_entry("earned", "WRONG", False, invoice=self.invoice.pk, machine=second.pk, amount=1)
        self.complete(second)
        w.InvoiceLine.objects.create(invoice=self.invoice, job_equipment=second, category="service",
            description="Visit B", quantity=1, unit_price=500, line_total=500)
        w.Invoice.objects.filter(pk=self.invoice.pk).update(subtotal=1500, discount=100, total=1550)
        self.create_entry("earned", "OVER", False, invoice=self.invoice.pk, machine=second.pk, amount=467)
        self.assertEqual(str(self.run_auto(False)).count("PREVIEW"), 2)
        self.run_auto()
        self.run_auto()
        self.assertEqual(Entry.objects.get(machine=second).amount, Decimal("466.67"))
        self.assertEqual(self.summary()["Recognized revenue"], 1400)

    def test_rental_whole_invoice(self):
        order = w.RentalOrder.objects.create(company=self.company, region=self.r,
            status="confirmed", reviewed_by=self.manager, reviewed_at=timezone.now())
        item = w.RentalItem.objects.create(region=self.r, code="GEN", name="Generator", category="Tools")
        line = w.RentalOrderLine.objects.create(order=order, item=item, name_snapshot=item.name,
            quantity=3, confirmed_quantity=2, returned_quantity=1)
        data = dict(invoice=self.invoice.pk, rental=line.pk)
        self.create_entry("earned", "REJECT", False, **data)
        w.InvoiceLine.objects.filter(pk=self.line.pk).update(category="other", job_equipment=None)
        saved = self.create_entry("earned", "RENT", **data)
        self.assertEqual(saved.amount, 1000)
        self.create_entry("earned", "DUP", False, **data)
        self.run_auto()
        self.assertEqual(self.summary()["Recognized revenue"], 1000)

    def test_labour_reclass_stays_in_day(self):
        month = (self.month - timedelta(days=1)).replace(day=1)
        day = month + timedelta(days=12)
        pay = self.create_entry("payroll", "PAY", date=month, basic=1000, employee=self.tech.employee.pk)
        self.create_entry("labour", "WORK", date=day, source=pay.pk, machine=self.machine.pk, amount=300)
        report = statement(self.manager, self.r, day, day)
        rows = next(t[2] for t in report["tables"] if t[0] == "Activity")
        self.assertEqual([x[0] for x in rows], [str(day), str(day)])
        self.assertEqual(dict(report["summary"])["Net profit"], 0)

    def test_manager_preview_apply_and_stale_approval(self):
        url = reverse("finance:controls", args=[self.r.pk])
        self.client.force_login(self.manager)
        data = dict(action="preview", since=str(self.month), job=self.service.pk)
        response = self.client.post(url, data)
        self.assertContains(response, "PREVIEW")
        self.assertFalse(Entry.objects.exists())
        submit = dict(data, action="apply", approval=response.context["approval"])
        self.client.post(url, dict(submit, hours="160"))
        self.assertFalse(Entry.objects.exists())
        self.assertContains(self.client.post(url, submit), "POSTED")
        self.client.post(url, submit)
        self.assertEqual(Entry.objects.count(), 1)

    def test_statement_vat_uses_latest_review_and_credit_issue_period(self):
        from .presentation import VAT

        credit = self.credit()

        def figures(day):
            report = statement(self.manager, self.r, day, day)
            return dict(next(rows for name, _, rows in report["tables"] if name == VAT))

        self.assertEqual(figures(self.today)["Adjusted VAT"], "Pending review")
        for value in (10, 15):
            CreditTaxReview.objects.create(credit=credit, tax=value, actor=self.manager, reason="Verified")
        self.assertEqual(figures(self.today)["Adjusted VAT"], 135)
        w.CreditNote.objects.filter(pk=credit.pk).update(issued_at=timezone.now() - timedelta(days=1))
        self.assertEqual(figures(self.today)["Adjusted VAT"], 150)
        self.assertEqual(figures(self.today - timedelta(days=1))["Adjusted VAT"], -15)

    def test_summary_export_scope(self):
        path = self.url("report", region_id=self.r.pk)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(path), "Summary PDF")
        self.assertEqual(self.client.get(path, {"format": "summary"})["Content-Type"], "application/pdf")
        for user in (self.tech, self.other_manager):
            self.client.force_login(user)
            self.assertIn(self.client.get(path, {"format": "summary"}).status_code, (403, 404))
