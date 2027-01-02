from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal as D
from threading import Barrier
from io import BytesIO
from uuid import uuid4
from django.test import (
    override_settings,
    TestCase,
    TransactionTestCase,
    skipUnlessDBFeature,
    Client,
)
from django.db import connections
from django.urls import reverse
from django.utils import timezone
from web import models as w
from . import tests as base
from .models import Entry, Vehicle, ReviewSnapshot, Expense, Receipt
from .forms import region_today
from .statements import statement


class Fixtures:
    setUp = base.FinanceTests.setUp
    staff = base.FinanceTests.staff
    url = base.FinanceTests.url
    attach = base.FinanceTests.attach
    payload = base.FinanceTests.payload

    def create_entry(self, kind, ref, ok=True, **fields):
        self.client.force_login(self.manager)
        data = dict(
            reference=ref,
            description="DEMO " + ref,
            token=str(uuid4()),
            confirm="on",
            date=region_today(self.r),
        )
        data.update(fields)
        resp = self.client.post(
            self.url("create", region_id=self.r.pk, kind=kind), data
        )
        self.assertEqual(
            resp.status_code,
            302 if ok else 200,
            (
                resp.context["form"].errors
                if resp.status_code == 200
                else resp.content[:300]
            ),
        )
        if ok:
            return Entry.objects.get(reference=ref)
        self.assertTrue(resp.context["form"].errors)

    def job(self):
        self.company = w.CustomerCompany.objects.create(
            account_holder=self.customer,
            region=self.r,
            name="DEMO",
            contact_name="QA",
            contact_email=self.customer.email,
        )
        site = w.CustomerSite.objects.create(
            company=self.company, region=self.r, name="Site", address="Warehouse"
        )
        self.service = w.ServiceJob.objects.create(
            company=self.company,
            site=site,
            region=self.r,
            job_type="service",
            description="DEMO JOB",
        )
        equipment = w.Equipment.objects.create(
            company=self.company,
            current_site=site,
            equipment_type=w.EquipmentType.objects.create(name="Demo forklift"),
        )
        self.machine = w.JobEquipment.objects.create(
            job=self.service, equipment=equipment, suffix="A"
        )
        today = region_today(self.r)
        self.invoice = w.Invoice.objects.create(
            company=self.company,
            region=self.r,
            job=self.service,
            currency="SAR",
            issue_date=today,
            due_date=today,
            status="issued",
            issued_at=timezone.now(),
            number="DEMO-1",
            subtotal=1000,
            tax_amount=150,
            total=1150,
        )

    def summary(self):
        t = region_today(self.r)
        return dict(statement(self.manager, self.r, t.replace(day=1), t)["summary"])


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Workspace(Fixtures, TestCase):
    def test_two_receipts_pdf_and_cross_use(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from reportlab.pdfgen.canvas import Canvas

        buf = BytesIO()
        c = Canvas(buf)
        c.drawString(100, 700, "Demo maintenance")
        c.save()

        def proof():
            return SimpleUploadedFile("demo.pdf", buf.getvalue(), "application/pdf")

        self.client.force_login(self.tech)
        data = self.payload()
        data.update(category="vehicle_maintenance", receipt=[proof(), self.attach()])
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        self.create_entry(
            "purchase",
            "DUPFILE",
            False,
            quantity=1,
            unit_cost=10,
            supplier="DEMO",
            evidence=proof(),
        )
        receipt = Receipt.objects.get(content_type="application/pdf")
        self.client.force_login(self.other_tech)
        self.assertEqual(
            self.client.get(
                self.url("receipt", pk=receipt.expense_id, receipt_id=receipt.pk)
            ).status_code,
            404,
        )

    def test_non_issued_and_wrong_region(self):
        self.job()
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="draft")
        self.create_entry("earned", "BAD", False, invoice=self.invoice.pk, amount=100)
        self.create_entry(
            "payroll",
            "BAD-SALARY",
            False,
            employee=self.other_manager.employee.pk,
            basic=100,
            date=region_today(self.r).replace(day=1),
        )
        self.assertEqual(Entry.objects.count(), 0)

    def test_reimbursement_does_not_move_net(self):
        expense = base.FinanceTests.claim(self, receipt=True)
        base.FinanceTests.decision(self, expense, "approved")
        self.assertEqual(self.summary()["Net profit"], -150)
        self.client.post(
            self.url("detail", pk=expense.pk),
            dict(
                action="reimburse",
                payment_method="bank_transfer",
                amount=100,
                paid_on=region_today(self.r),
                reference="DEMO",
                token=str(uuid4()),
            ),
        )
        self.assertEqual(expense.reimbursements.count(), 1)
        self.assertEqual(self.summary()["Net profit"], -150)

    def test_access(self):
        path = self.url("report", region_id=self.r.pk)
        for user, code in [
            (self.admin_user, 403),
            (self.tech, 403),
            (self.other_manager, 404),
            (self.global_manager, 200),
        ]:
            self.client.force_login(user)
            self.assertEqual(self.client.get(path).status_code, code)
            self.assertEqual(self.client.get(path + "?format=pdf").status_code, code)
        for name in ("updates", "desk"):
            self.assertEqual(self.client.get(self.url(name)).status_code, 200)
        self.assertEqual(
            self.client.get(self.url("category", region_id=self.r.pk)).status_code, 200
        )
        from .models import KINDS

        for kind in KINDS:
            self.assertEqual(
                self.client.get(
                    self.url("create", region_id=self.r.pk, kind=kind)
                ).status_code,
                200,
            )

    def test_material_consumption(self):
        self.job()
        p = self.create_entry(
            "purchase",
            "HOSE",
            supplier="DEMO",
            quantity=3,
            unit_cost=100,
            freight=6,
            exception="DEMO waiver",
        )
        self.assertEqual(self.summary()["Direct costs"], 0)
        self.create_entry(
            "use", "USE", source=p.pk, quantity=2, machine=self.machine.pk
        )
        self.create_entry(
            "use", "EXCESS", False, source=p.pk, quantity=2, machine=self.machine.pk
        )
        self.assertEqual(self.summary()["Net profit"], -204)
        self.assertEqual(self.summary()["Net margin"], "—")
        self.create_entry("reverse", "BAD", False, source=p.pk)

    def test_salary_and_labour(self):
        self.job()
        d = dict(
            date=region_today(self.r).replace(day=1),
            employee=self.tech.employee.pk,
            basic=1000,
            deductions=100,
            employer=50,
        )
        p = self.create_entry("payroll", "MONTH", **d)
        self.create_entry("payroll", "DUP", False, **d)
        self.create_entry(
            "labour", "ALLOCATE", source=p.pk, machine=self.machine.pk, amount=300
        )
        self.create_entry(
            "labour", "EXCESS", False, source=p.pk, machine=self.machine.pk, amount=751
        )
        self.create_entry("salary_paid", "PAID", source=p.pk, amount=900)
        self.create_entry("salary_paid", "TWICE", False, source=p.pk, amount=1)
        result = self.summary()
        self.assertEqual(result["Operating costs"], 750)
        self.assertEqual(result["Direct costs"], 300)
        self.assertEqual(result["Net profit"], -1050)

    def test_invoice_cap_and_void(self):
        self.job()
        self.create_entry("earned", "SALE", invoice=self.invoice.pk, amount=1000)
        self.create_entry("earned", "DUP", False, invoice=self.invoice.pk, amount=1)
        w.CreditNote.objects.create(
            invoice=self.invoice, number="DEMO-CR", amount=50, reason="QA"
        )
        self.assertEqual(self.summary()["Net profit"], 950)
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="void")
        self.assertEqual(self.summary()["Net profit"], 0)

    def test_rental_partial_and_amc(self):
        self.job()
        order = w.RentalOrder.objects.create(
            company=self.company,
            region=self.r,
            status="confirmed",
            reviewed_by=self.manager,
            reviewed_at=timezone.now(),
        )
        item = w.RentalItem.objects.create(
            region=self.r, code="demo", name="Demo", category="Tools"
        )
        line = w.RentalOrderLine.objects.create(
            order=order,
            item=item,
            name_snapshot="Demo",
            quantity=3,
            confirmed_quantity=3,
            returned_quantity=1,
        )
        today = region_today(self.r)
        terms = self.create_entry(
            "terms",
            "AGREEMENT",
            rental=line.pk,
            amount=900,
            start=today,
            end=today + timedelta(days=5),
        )
        self.assertEqual(terms.details["returned"], 1)
        self.assertEqual(self.summary()["Recognized revenue"], 0)
        contract = w.AMCContract.objects.create(
            company=self.company,
            contract_number="AMC-DEMO",
            status="active",
            start_date=today,
            end_date=today + timedelta(days=365),
        )
        self.create_entry(
            "earned", "RENT", invoice=self.invoice.pk, rental=line.pk, amount=200
        )
        self.create_entry(
            "earned", "AMC", False, invoice=self.invoice.pk, contract=contract.pk, amount=100
        )
        self.create_entry(
            "direct", "AMC-COST", contract=contract.pk, amount=150, supplier="DEMO"
        )
        self.assertEqual(self.summary()["Gross profit"], 50)

    def test_vehicle_and_multiple_proofs(self):
        self.client.force_login(self.tech)
        self.client.post(
            self.url("vehicles"),
            dict(plate="abc 123", details="Demo", ownership="personal"),
        )
        v = Vehicle.objects.get()
        self.assertEqual(v.state, "pending")
        self.client.force_login(self.manager)
        self.client.post(
            self.url("manage_vehicle", region_id=self.r.pk, pk=v.pk),
            dict(
                plate=v.plate,
                details="Demo",
                ownership="personal",
                state="active",
                employee=self.tech.employee.pk,
            ),
        )
        data = self.payload()
        data.update(vehicle=v.pk, receipt=[self.attach(), self.attach("blue")])
        self.client.force_login(self.other_tech)
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 200)
        data["receipt"] = [self.attach(), self.attach("blue")]
        self.client.force_login(self.tech)
        self.assertEqual(self.client.post(self.url("new"), data).status_code, 302)
        self.assertEqual(Expense.objects.get().vehicle_number, "ABC123")
        self.assertEqual(Receipt.objects.filter(current=True).count(), 2)

    def test_snapshot_exports_reversal(self):
        end = region_today(self.r).replace(day=1) - timedelta(days=1)
        e = self.create_entry(
            "overhead",
            "RENT",
            amount=200,
            category="Rent",
            supplier="DEMO",
            date=end,
            evidence=self.attach(),
        )
        link = (
            self.url("report", region_id=self.r.pk)
            + f"?start={end.replace(day=1)}&end={end}"
        )
        self.assertEqual(
            self.client.post(link, {"reason": "Month check"}).status_code, 302
        )
        self.create_entry("reverse", "REFUND", source=e.pk)
        snap = ReviewSnapshot.objects.get()
        self.assertEqual(D(dict(snap.report["summary"])["Net profit"]), -200)
        self.assertEqual(
            dict(self.client.get(link).context["data"]["summary"])["Net profit"], 0
        )
        from openpyxl import load_workbook
        from pypdf import PdfReader

        view = self.url("snapshot", pk=snap.pk)
        book = load_workbook(BytesIO(self.client.get(view + "?format=xlsx").content))
        self.assertEqual(D(book.active["B12"].value), -200)
        pdf = PdfReader(BytesIO(self.client.get(view + "?format=pdf").content))
        self.assertIn("Net profit", pdf.pages[0].extract_text())
        self.client.force_login(self.other_manager)
        self.assertEqual(self.client.get(view).status_code, 404)
        self.assertEqual(self.client.get(self.url("proof", pk=e.pk)).status_code, 404)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LockTests(Fixtures, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_managers_same_invoice(self):
        self.job()
        gate = Barrier(2)

        def run(ref):
            try:
                client = Client()
                client.force_login(self.manager)
                gate.wait(timeout=10)
                return client.post(
                    self.url("create", region_id=self.r.pk, kind="earned"),
                    dict(
                        invoice=self.invoice.pk,
                        amount=700,
                        reference=ref,
                        description="DEMO",
                        date=region_today(self.r),
                        token=str(uuid4()),
                        confirm="on",
                    ),
                ).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(run, ["FIRST", "SECOND"])), [200, 302])
        self.assertEqual(Entry.objects.count(), 1)
