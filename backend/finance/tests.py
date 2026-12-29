from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from uuid import uuid4
from PIL import Image
from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from web import models as m
from .models import Expense, Receipt, Reimbursement
from .forms import region_today
from .reporting import overview_rows


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class FinanceTests(TestCase):
    def staff(self, name, group, region=None, *, global_scope=False):
        user = m.User.objects.create_user(
            name + "@example.test", "Test-only-42!", is_active=True, is_staff=True,
            account_status="active")
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        m.EmployeeProfile.objects.create(user=user, employee_id=name,
                                         job_title=group, region=region, global_scope=global_scope)
        return user

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.media = override_settings(MEDIA_ROOT=self.temp.name)
        self.media.enable()
        self.addCleanup(self.media.disable)
        self.r, _ = m.Region.objects.get_or_create(name="Riyadh", defaults={"code": "RYD", "currency": "SAR"})
        self.j, _ = m.Region.objects.get_or_create(name="Jeddah", defaults={"code": "JED", "currency": "SAR"})
        self.manager = self.staff("FIN-M3", "Manager", self.r)
        self.other_manager = self.staff("FIN-M2", "Manager", self.j)
        self.global_manager = self.staff("FIN-M1", "Manager", global_scope=True)
        self.tech = self.staff("FIN-T1", "Technician", self.r)
        self.other_tech = self.staff("FIN-T2", "Technician", self.r)
        self.admin_user = self.staff("FIN-A1", "Admin", self.r)
        self.customer = m.User.objects.create_user(
            "finance-customer@example.test", "Test-only-42!", is_active=True, account_status="active")

    def payload(self, **changes):
        return dict(category="fuel", amount="150.00", incurred_on=region_today(self.r).isoformat(),
                    description="DEMO VEHICLE — FUEL EXPENSE", vehicle_number="DEMO-ABC-1234",
                    funding="personal", payment_method="cash", reference="DEMO-REFUEL-1",
                    missing_receipt_reason="Demo: receipt not available", token=str(uuid4()), **changes)

    def url(self, name, **kwargs):
        return reverse("finance:" + name, kwargs=kwargs)

    def attach(self, shade="red"):
        data = BytesIO()
        Image.new("RGB", (12, 12), shade).save(data, "PNG")
        return SimpleUploadedFile("receipt.png", data.getvalue(), "image/png")

    def claim(self, *, receipt=False):
        self.client.force_login(self.tech)
        data = self.payload()
        if receipt:
            data.update(receipt=self.attach(), missing_receipt_reason="")
        response = self.client.post(self.url("new"), data)
        self.assertEqual(response.status_code, 302, response.content[:1000])
        return Expense.objects.latest("pk")

    def decision(self, expense, choice, reason=""):
        self.client.force_login(self.manager)
        return self.client.post(self.url("detail", pk=expense.pk),
                                dict(action="review", decision=choice, reason=reason))

    def test_access_matrix_and_direct_urls(self):
        for user in (self.tech, self.other_tech, self.admin_user):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url("overview")).status_code, 403)
            self.assertEqual(self.client.get(self.url("approvals")).status_code, 403)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.url("overview")).status_code, 302)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(self.url("overview")).status_code, 200)
        self.assertEqual(self.client.get(self.url("approvals")).status_code, 200)

    def test_explicit_expense_permission_does_not_grant_finance(self):
        self.admin_user.user_permissions.add(Permission.objects.get(
            content_type__app_label="finance", codename="submit_staff_expense"))
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(self.url("new")).status_code, 200)
        self.assertEqual(self.client.get(self.url("overview")).status_code, 403)

    def test_submit_own_identity_and_receipt_scope(self):
        claim = self.claim(receipt=True)
        self.assertEqual(claim.employee_id, self.tech.employee.pk)
        self.assertEqual(claim.region_id, self.r.pk)
        self.assertEqual(claim.currency, "SAR")
        evidence = claim.receipts.get()
        path = self.url("receipt", pk=claim.pk, receipt_id=evidence.pk)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        b"".join(response.streaming_content)
        for user in (self.other_tech, self.other_manager):
            self.client.force_login(user)
            self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.client.force_login(self.global_manager)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        b"".join(response.streaming_content)

    def test_missing_receipt_requires_reason_and_bad_file_rejected(self):
        self.client.force_login(self.tech)
        data = self.payload()
        data["missing_receipt_reason"] = ""
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 200)
        self.assertEqual(Expense.objects.count(), 0)
        data["receipt"] = SimpleUploadedFile("fake.png", b"no image", "image/png")
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 200)
        self.assertEqual(Expense.objects.count(), 0)

    def test_duplicate_receipt_and_submission_token(self):
        self.client.force_login(self.tech)
        data = self.payload()
        data["receipt"] = self.attach()
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        data["receipt"] = self.attach()
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        self.assertEqual(Expense.objects.count(), 1)
        data["token"] = str(uuid4())
        data["receipt"] = self.attach()
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 200)
        self.assertEqual(Expense.objects.count(), 1)
        data["receipt"] = self.attach("blue")
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        self.assertEqual(Expense.objects.count(), 2)

    def test_correction_approval_and_history(self):
        claim = self.claim(receipt=True)
        self.assertEqual(self.decision(claim, "correction").status_code, 200)
        self.assertEqual(self.decision(claim, "correction", "Verify price.").status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.status, Expense.Status.CORRECTION)
        self.client.force_login(self.tech)
        data = self.payload()
        data["amount"] = "120.00"
        self.assertEqual(self.client.post(self.url("correct", pk=claim.pk), data).status_code, 302)
        self.assertEqual(self.decision(claim, "approved").status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.amount, Decimal("120.00"))
        self.assertEqual(claim.status, Expense.Status.APPROVED)
        self.assertEqual(list(claim.events.values_list("action", flat=True)),
                         ["submitted", "correction", "resubmitted", "approved"])
        self.assertEqual(claim.events.first().snapshot["amount"], "150.00")
        self.client.force_login(self.tech)
        self.assertEqual(self.client.post(self.url("correct", pk=claim.pk), data).status_code, 403)

    def test_reimbursement_does_not_duplicate_expense(self):
        claim = self.claim()
        self.decision(claim, "approved", "Reviewed missing receipt exception.")
        token = str(uuid4())
        data = dict(action="reimburse", payment_method="bank_transfer", amount="100.00", paid_on=region_today(self.r).isoformat(),
                    reference="DEMO-PAY-1", token=token)
        url = self.url("detail", pk=claim.pk)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        data.update(amount="51.00", reference="DEMO-PAY-2", token=str(uuid4()))
        self.assertEqual(self.client.post(url, data).status_code, 200)
        data["amount"] = "50.00"
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(Reimbursement.objects.count(), 2)
        rows = overview_rows(self.manager, region_today(self.r), region_today(self.r))
        row = next(r for r in rows if r["currency"] == "SAR")
        self.assertEqual(row["approved_expenses"], Decimal("150.00"))
        self.assertEqual(row["unapproved_expenses"], Decimal("0.00"))

    def test_region_filter_and_rejected_claim(self):
        claim = self.claim()
        self.client.force_login(self.other_manager)
        self.assertEqual(self.client.get(self.url("detail", pk=claim.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.url("detail", pk=claim.pk),
                                         dict(action="review", decision="approved")).status_code, 404)
        self.assertEqual(self.decision(claim, "rejected", "Not a business cost.").status_code, 302)
        rows = overview_rows(self.manager, region_today(self.r), region_today(self.r))
        self.assertEqual(rows[0]["approved_expenses"], Decimal("0.00"))
        self.assertEqual(rows[0]["unapproved_expenses"], Decimal("0.00"))

    def test_billing_period_sources_not_double_counted(self):
        company = m.CustomerCompany.objects.create(account_holder=self.customer, region=self.r,
            name="DEMO FINANCE", contact_name="Demo", contact_email=self.customer.email)
        site = m.CustomerSite.objects.create(company=company, region=self.r, name="Demo site", address="Warehouse")
        job = m.ServiceJob.objects.create(company=company, site=site, region=self.r,
                                         job_type="service", description="Demo repair")
        today = region_today(self.r)
        invoice = m.Invoice.objects.create(company=company, region=self.r, job=job, currency="SAR",
            issue_date=today, due_date=today, status="issued", issued_at=timezone.now(),
            number="DEMO-FIN-001", subtotal=Decimal("1000.00"), tax_amount=Decimal("150.00"),
            total=Decimal("1150.00"))
        m.Payment.objects.create(invoice=invoice, amount=Decimal("300.00"), paid_at=timezone.now(), method="cash")
        m.CreditNote.objects.create(invoice=invoice, number="DEMO-FIN-CREDIT", amount=Decimal("50.00"),
                                    reason="Demo correction")
        m.Invoice.objects.create(company=company, region=self.r, job=job,
            currency="SAR", issue_date=today, due_date=today, subtotal=Decimal("99.00"), total=Decimal("99.00"))
        equipment = m.Equipment.objects.create(company=company, current_site=site,
            equipment_type=m.EquipmentType.objects.create(name="DEMO finance forklift"))
        machine = m.JobEquipment.objects.create(job=job, equipment=equipment, suffix="A", status="completed")
        m.PendingServiceCharge.objects.create(job_equipment=machine, amount=Decimal("150.00"),
            description="Demo pending charge", published_at=timezone.now())
        row = overview_rows(self.manager, today, today)[0]
        self.assertEqual(row["billed"], Decimal("1150.00"))
        self.assertEqual(row["billed_ex_tax"], Decimal("1000.00"))
        self.assertEqual(row["collected"], Decimal("300.00"))
        self.assertEqual(row["credits"], Decimal("50.00"))
        self.assertEqual(row["receivable"], Decimal("800.00"))
        self.assertEqual(row["pending"], Decimal("150.00"))

    def test_missing_receipt_requires_explicit_approval_and_company_funding_no_reimbursement(self):
        self.client.force_login(self.tech)
        data = self.payload()
        data["funding"] = "company"
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        claim = Expense.objects.latest("pk")
        self.assertEqual(self.decision(claim, "approved").status_code, 200)
        claim.refresh_from_db()
        self.assertEqual(claim.status, Expense.Status.PENDING)
        self.assertEqual(self.decision(claim, "approved", "Verified company cash use.").status_code, 302)
        result = self.client.post(self.url("detail", pk=claim.pk), dict(
            action="reimburse", payment_method="bank_transfer", amount="50.00", paid_on=region_today(self.r).isoformat(),
            reference="DEMO-CASH", token=str(uuid4())))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(Reimbursement.objects.count(), 0)

    def test_global_overview_keeps_currencies_separate(self):
        second = m.Region.objects.create(name="DEMO UAE", code="FINAE", currency="AED", timezone="Asia/Dubai")
        user = self.staff("FIN-TAE", "Technician", second)
        self.client.force_login(user)
        data = self.payload()
        data["incurred_on"] = region_today(second).isoformat()
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        claim = Expense.objects.latest("pk")
        self.assertEqual(claim.currency, "AED")
        self.client.force_login(self.global_manager)
        self.assertEqual(self.client.post(self.url("detail", pk=claim.pk), dict(
            action="review", decision="approved", reason="Verified expense.")).status_code, 302)
        rows = overview_rows(self.global_manager, region_today(second), region_today(second))
        aed = next(row for row in rows if row["currency"] == "AED")
        sar = next(row for row in rows if row["currency"] == "SAR")
        self.assertEqual(aed["approved_expenses"], Decimal("150.00"))
        self.assertEqual(sar["approved_expenses"], Decimal("0.00"))
        self.assertFalse(any(row["currency"] == "AED" for row in overview_rows(
            self.manager, region_today(second), region_today(second))))
