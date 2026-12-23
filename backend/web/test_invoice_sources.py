from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from . import invoice_sources as sources, models as m, test_portal as fixtures


class BillingFixtures:
    company = fixtures.PortalTests.company
    job = fixtures.PortalTests.job
    machine_and_technician = fixtures.PortalTests.machine_and_technician
    report = fixtures.PortalTests.report

    def setup_billing(self):
        fixtures.PortalTests.setUp(self)
        report = self.report()
        report.status = "approved"
        report.save()
        self.machine = report.job_equipment
        self.job_record = self.machine.job
        # SQLite's existing decimal check constraints use floating arithmetic.
        # Use exact binary fractions there; PostgreSQL tests real cent rounding.
        discount, tax = (33.33, 130) if connection.vendor == "postgresql" else (33.75, 135)
        self.quote = self.make_quote(report, "BILL-Q1", [600, 200, 100], discount, tax)
        self.lines = list(self.quote.lines.all())
        self.browser = Client()
        self.browser.force_login(self.staff)

    def make_quote(self, report, number, amounts, discount=0, tax=0, status="approved", version=1):
        sub = sum(Decimal(str(v)) for v in amounts)
        discount, tax = Decimal(str(discount)), Decimal(str(tax))
        now = timezone.now()
        quote = m.Quotation.objects.create(
            job_equipment=report.job_equipment, inspection_report=report,
            region=report.job_equipment.job.region, currency="SAR", number=number,
            status=status, version=version,
            sent_at=now if status != "draft" else None,
            expires_at=now + timedelta(days=5) if status != "draft" else None,
            decided_at=now if status in ("approved", "rejected") else None,
            subtotal=sub, discount=discount, tax_amount=tax, total=sub-discount+tax,
        )
        for index, amount in enumerate(amounts):
            quantity = Decimal("4") if index == 0 else Decimal("1")
            quote.lines.create(
                category="part" if index == 0 else "misc", description=f"{number} item {index + 1}",
                quantity=quantity, unit_price=Decimal(str(amount))/quantity,
                line_total=amount, display_order=index,
            )
        return quote

    def another_report(self, *, job=None):
        job = job or self.job_record
        equipment = m.Equipment.objects.create(
            company=job.company, current_site=job.site, equipment_type=self.e.equipment_type,
        )
        machine = m.JobEquipment.objects.create(
            job=job, equipment=equipment,
            suffix=chr(ord("A") + job.machines.count()), status="completed",
        )
        return m.InspectionReport.objects.create(
            job_equipment=machine, technician=self.machine.assigned_technician,
            inspected_at=timezone.now(), status="approved",
        )

    def draft(self, job=None):
        job = job or self.job_record
        return m.Invoice.objects.create(
            job=job, company=job.company, region=job.region, currency=job.region.currency,
            due_date=timezone.localdate() + timedelta(days=7),
        )

    def task(self, invoice, name):
        return reverse("portal-workflow", args=[name, invoice.pk])

    def import_lines(self, invoice, *lines):
        return self.browser.post(self.task(invoice, "invoice-import-quotation"),
                                 {"lines": [line.pk for line in lines]})

    def issue(self, invoice, **data):
        return self.browser.post(self.task(invoice, "invoice-issue"), data)

    def direct(self, invoice, source):
        return m.InvoiceLine(invoice=invoice, quotation_line=source,
                             **sources.source_values(source))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class InvoiceSourceTests(BillingFixtures, APITestCase):
    def setUp(self):
        self.setup_billing()

    def test_multi_machine_partial_invoices_reconcile_discount_tax(self):
        other_quote = self.make_quote(self.another_report(), "BILL-Q2", [500], 25, 75)
        fourth = other_quote.lines.get()
        first, second = self.draft(), self.draft()
        change = reverse("admin:web_invoice_change", args=[first.pk])
        self.assertContains(self.browser.get(change), "Import approved quotation lines")
        page = self.browser.get(self.task(first, "invoice-import-quotation"))
        self.assertContains(page, "BILL-Q1 item 1")
        self.assertContains(page, "BILL-Q2 item 1")
        self.assertEqual(self.import_lines(first, self.lines[0], fourth).status_code, 302)
        self.assertEqual(first.lines.count(), 2)
        line = first.lines.get(quotation_line=self.lines[0])
        self.assertEqual(line.quantity, Decimal("4"))
        self.assertEqual(line.unit_price, Decimal("150"))
        self.assertEqual(line.job_equipment, self.machine)
        self.assertContains(self.browser.get(change), "Draft invoice review")
        self.assertNotContains(self.browser.get(self.task(second, "invoice-import-quotation")), "BILL-Q1 item 1")
        self.assertEqual(self.import_lines(second, self.lines[0], self.lines[1]).status_code, 200)
        self.assertFalse(second.lines.exists())
        self.assertEqual(self.import_lines(second, self.lines[1], self.lines[2]).status_code, 302)
        self.assertEqual(second.lines.get(quotation_line=self.lines[1]).category, "other")
        self.assertEqual(self.issue(first, tax_amount="1").status_code, 200)
        self.assertEqual(self.issue(first).status_code, 302)
        self.assertEqual(self.issue(second).status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.quote.refresh_from_db()
        other_quote.refresh_from_db()
        for name in ("subtotal", "discount", "tax_amount", "total"):
            self.assertEqual(getattr(first, name)+getattr(second, name),
                             getattr(self.quote, name)+getattr(other_quote, name))
        self.assertFalse(sources.available_sources(self.draft()).exists())

    def test_approval_scope_and_history(self):
        other_job = self.job()
        unrelated = self.make_quote(self.another_report(job=other_job), "OTHER", [140]).lines.get()
        rejected = self.make_quote(self.another_report(), "REJECT", [20], status="rejected").lines.get()
        draft = self.make_quote(self.another_report(job=self.job()), "DRAFT", [20], status="draft").lines.get()
        historical = self.make_quote(self.another_report(job=self.job_record), "HIST", [20], status="superseded").lines.get()
        invoice = self.draft()
        self.assertSetEqual(set(sources.available_sources(invoice).values_list("pk", flat=True)),
                            {line.pk for line in self.lines})
        for source in (unrelated, rejected, draft, historical):
            self.assertEqual(self.import_lines(invoice, source).status_code, 200)
            with self.assertRaises(ValidationError):
                self.direct(invoice, source).save()
        self.assertFalse(invoice.lines.exists())

    def test_dropdown_import_edit_and_release(self):
        first, second = self.draft(), self.draft()
        source = self.lines[0]
        url = reverse("admin:web_invoiceline_add")
        choice = {"choice_invoice": first.pk, "choice_job_equipment": self.machine.pk}
        page = self.browser.get(url, choice)
        self.assertContains(page, 'data-source-unit-price="150.00"')
        self.assertIn(source, page.context["adminform"].form.fields["quotation_line"].queryset)
        unrelated = self.draft(self.job())
        wrong_job = self.browser.get(url, dict(choice, choice_invoice=unrelated.pk))
        self.assertNotIn(source, wrong_job.context["adminform"].form.fields["quotation_line"].queryset)
        data = dict(invoice=first.pk, quotation_line=source.pk, job_equipment=self.machine.pk,
                    category="part", description=source.description, quantity="4",
                    unit_price="150", display_order=0)
        self.assertEqual(self.browser.post(url, dict(data, unit_price="1")).status_code, 200)
        self.assertFalse(first.lines.exists())
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        line = first.lines.get()
        choice["choice_invoice"] = second.pk
        page = self.browser.get(url, choice)
        self.assertNotIn(source, page.context["adminform"].form.fields["quotation_line"].queryset)
        self.assertEqual(self.browser.post(url, dict(data, invoice=second.pk)).status_code, 200)
        with self.assertRaises(ValidationError):
            self.direct(second, source).save()
        edit = reverse("admin:web_invoiceline_change", args=[line.pk])
        self.assertNotIn("quantity", self.browser.get(edit).context["adminform"].form.fields)
        self.assertEqual(self.browser.post(edit, {"display_order": 2, "quantity": 1}).status_code, 302)
        line.refresh_from_db()
        self.assertEqual(line.quantity, Decimal("4"))
        line.quantity = 1
        with self.assertRaises(ValidationError):
            line.save()
        self.assertEqual(self.browser.post(self.task(first, "invoice-remove-quotation"),
                                           {"lines": [line.pk]}).status_code, 302)
        self.assertIn(source, sources.available_sources(second))
        self.assertEqual(self.import_lines(second, source).status_code, 302)
        self.assertEqual(self.browser.post(self.task(second, "invoice-discard"), {"confirm": "on"}).status_code, 302)
        self.assertIn(source, sources.available_sources(first))

    def test_valid_void_releases_source_credit_does_not(self):
        first, second = self.draft(), self.draft()
        source = self.lines[0]
        self.assertEqual(self.import_lines(first, source).status_code, 302)
        self.assertEqual(self.issue(first).status_code, 302)
        self.assertNotIn(source, sources.available_sources(second))
        self.assertEqual(self.browser.post(self.task(first, "invoice-void"), {"reason": "Reissue"}).status_code, 302)
        self.assertIn(source, sources.available_sources(second))
        self.assertEqual(first.lines.count(), 1)
        self.assertEqual(self.import_lines(second, source).status_code, 302)
        self.assertEqual(self.issue(second).status_code, 302)
        second.refresh_from_db()
        m.CreditNote.objects.create(invoice=second, number="CREDIT-1",
                                    reason="Adjustment", amount=second.total, created_by=self.staff)
        self.assertNotIn(source, sources.available_sources(self.draft()))
        self.assertEqual(self.browser.post(self.task(second, "invoice-void"), {"reason": "Reissue"}).status_code, 200)

    def test_manual_pending_charges_and_payment_preserved(self):
        invoice = self.draft()
        source = self.lines[0]
        self.machine.status = "completed"
        self.machine.save()
        charge = m.PendingServiceCharge.objects.create(job_equipment=self.machine, amount=100,
                                                      description="Additional charge", published_at=timezone.now())
        self.assertEqual(self.import_lines(invoice, source).status_code, 302)
        self.assertEqual(self.browser.post(self.task(invoice, "invoice-add-charges"), {"charges": [charge.pk]}).status_code, 302)
        m.InvoiceLine.objects.create(invoice=invoice, category="service", description="Manual work",
                                     quantity=1, unit_price=50, line_total=50)
        self.assertEqual(self.issue(invoice, discount=151, tax_amount=15).status_code, 200)
        self.assertEqual(self.issue(invoice, discount=5, tax_amount=15).status_code, 302)
        invoice.refresh_from_db()
        discount, tax = sources.allocate_quote(self.quote)[source.pk]
        self.assertEqual(invoice.discount, discount + 5)
        self.assertEqual(invoice.tax_amount, tax + 15)
        self.assertEqual(invoice.subtotal, Decimal("750"))
        m.Payment.objects.create(invoice=invoice, amount=100, method="cash", paid_at=timezone.now())
        self.assertEqual(invoice.balance_due, invoice.total - 100)
        charge.refresh_from_db()
        self.assertEqual(charge.invoice_line.invoice_id, invoice.pk)

    def test_legacy_duplicate_and_tampered_line_block_issue(self):
        first, second = self.draft(), self.draft()
        source = self.lines[0]
        self.assertEqual(self.import_lines(first, source).status_code, 302)
        # Simulate historical invalid data predating this feature.
        m.InvoiceLine.objects.bulk_create([self.direct(second, source)])
        self.assertEqual(self.issue(first).status_code, 200)
        self.assertEqual(self.issue(second).status_code, 200)
        second.lines.all().delete()
        first.lines.update(quantity=1, line_total=150)
        self.assertEqual(self.issue(first).status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.status, "draft")

    def test_scoped_import_and_permission(self):
        invoice = self.draft()
        worker = m.User.objects.create_user("limited-billing@example.com", is_staff=True,
                                            is_active=True, account_status="active")
        profile = m.EmployeeProfile.objects.create(user=worker, employee_id="LIMITED",
                                                  region=self.j, job_title="Manager")
        perms = Permission.objects.filter(codename__in=("view_invoice", "change_invoice",
                                             "add_invoiceline", "view_quotation", "view_quotationline"))
        worker.user_permissions.add(*perms)
        self.browser.force_login(worker)
        url = self.task(invoice, "invoice-import-quotation")
        self.assertEqual(self.browser.get(url).status_code, 404)
        self.assertEqual(self.import_lines(invoice, self.lines[0]).status_code, 404)
        profile.region = self.r
        profile.save()
        worker.user_permissions.remove(Permission.objects.get(codename="view_quotationline"))
        self.browser.force_login(worker)
        self.assertEqual(self.browser.get(url).status_code, 403)
        self.assertFalse(invoice.lines.exists())

    def test_header_cannot_retarget_linked_invoice(self):
        invoice = self.draft()
        self.assertEqual(self.import_lines(invoice, self.lines[0]).status_code, 302)
        invoice.job = self.job()
        with self.assertRaises(ValidationError):
            invoice.save()
        invoice.refresh_from_db()
        self.assertEqual(invoice.job_id, self.job_record.pk)

    def test_rounding_reconciles_exactly_and_zero_subtotal(self):
        quote = self.make_quote(self.another_report(job=self.job()), "ROUND", ["0.04", "0.01", "0.01"], ".01", ".01")
        allocations = sources.allocate_quote(quote)
        self.assertEqual(sum(d for d, _ in allocations.values()), quote.discount)
        self.assertEqual(sum(t for _, t in allocations.values()), quote.tax_amount)
        zero = self.make_quote(self.another_report(job=self.job()), "ZERO", [0, 0], 0, ".01")
        self.assertEqual(sum(t for _, t in sources.allocate_quote(zero).values()), Decimal(".01"))


@skipUnless(connection.vendor == "postgresql", "Tests PostgreSQL quotation source row locking")
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class InvoiceSourceConcurrencyTests(BillingFixtures, TransactionTestCase):
    def setUp(self):
        # TransactionTestCase flushes data, including migration-seeded regions.
        for name, code in (("Riyadh", "RYD"), ("Jeddah", "JED")):
            m.Region.objects.get_or_create(name=name, defaults={
                "code": code, "currency": "SAR", "timezone": "Asia/Riyadh",
            })
        # The shared setup expects a REST test client.
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.setup_billing()

    def test_same_source_cannot_be_reserved_by_concurrent_drafts(self):
        invoices = [self.draft(), self.draft()]
        gate = Barrier(2)
        source_id = self.lines[0].pk
        def reserve(invoice):
            try:
                source = m.QuotationLine.objects.get(pk=source_id)
                gate.wait(timeout=10)
                self.direct(invoice, source).save()
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(reserve, invoices)), [True, False])
        self.assertEqual(m.InvoiceLine.objects.filter(quotation_line_id=source_id).count(), 1)

    def test_concurrent_bulk_imports_use_same_reservation(self):
        invoices = [self.draft(), self.draft()]
        gate = Barrier(2)
        def reserve(invoice):
            try:
                browser = Client()
                browser.force_login(m.User.objects.get(pk=self.staff.pk))
                gate.wait(timeout=10)
                response = browser.post(self.task(invoice, "invoice-import-quotation"),
                                        {"lines": [self.lines[0].pk]})
                return response.status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(reserve, invoices)), [302, 200])
        self.assertEqual(m.InvoiceLine.objects.filter(quotation_line_id=self.lines[0].pk).count(), 1)
