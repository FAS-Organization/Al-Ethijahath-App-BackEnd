from datetime import timedelta
from decimal import Decimal as D
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone
from web import models as w
from .models import Entry, Alert, PeriodEvent
from .automation import reconcile
from .test_workspace import Fixtures
from .forms import region_today


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ServiceAutomationTests(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.job()
        self.now = timezone.now()
        self.today = region_today(self.r)
        self.month = self.today.replace(day=1)
        self.machine.status = "completed"
        self.machine.save(update_fields=["status"])
        self.card = w.JobCompletionCard.objects.create(
            job_equipment=self.machine, technician=self.tech.employee, completed_at=self.now,
            status="approved", finalized_at=self.now, work_summary="Repair", final_condition="OK")
        w.InvoiceLine.objects.bulk_create([w.InvoiceLine(
            invoice=self.invoice, job_equipment=self.machine, category="service",
            quantity=1, unit_price=1000, line_total=1000, description="Test service")])

    def run_auto(self, apply=True, hours=None):
        return reconcile(self.manager, self.r.pk, self.month, hours, apply, self.service.pk)

    def test_preview_apply_repeat_and_credit_void(self):
        self.assertIn("PREVIEW", str(self.run_auto(False)))
        self.assertFalse(Entry.objects.exists())
        self.assertFalse(Alert.objects.exists())
        self.run_auto()
        self.run_auto()
        e = Entry.objects.get()
        self.assertEqual((e.kind, e.amount, e.machine), ("earned", 1000, self.machine))
        self.assertEqual(self.summary()["Net profit"], 1000)
        self.assertEqual(Alert.objects.filter(recipient=self.manager).count(), 1)
        self.assertFalse(Alert.objects.filter(recipient=self.other_manager).exists())
        w.CreditNote.objects.create(invoice=self.invoice, number="TEST", amount=50, reason="QA")
        self.run_auto()
        self.assertEqual(self.summary()["Recognized revenue"], 950)
        w.Invoice.objects.filter(pk=self.invoice.pk).update(status="void")
        self.assertEqual(self.summary()["Recognized revenue"], 0)

    def test_manual_partial_and_reversal_preserved(self):
        e = self.create_entry("earned", "PARTIAL", invoice=self.invoice.pk, amount=10)
        self.run_auto()
        self.assertEqual(Entry.objects.count(), 1)
        self.create_entry("reverse", "UNDO", source=e.pk)
        self.run_auto()
        self.assertEqual(self.summary()["Recognized revenue"], 0)

    def test_invalid_work_and_mixed_lines(self):
        self.card.status = "draft"
        self.card.save(update_fields=["status"])
        self.run_auto()
        self.card.status = "approved"
        self.card.save(update_fields=["status"])
        w.JobEquipment.objects.filter(pk=self.machine.pk).update(status="in_progress")
        self.run_auto()
        w.JobEquipment.objects.filter(pk=self.machine.pk).update(status="completed")
        w.ServiceJob.objects.filter(pk=self.service.pk).update(job_type="amc")
        self.run_auto()
        w.ServiceJob.objects.filter(pk=self.service.pk).update(job_type="service")
        w.InvoiceLine.objects.filter(invoice=self.invoice).update(job_equipment=None)
        self.run_auto()
        self.assertFalse(Entry.objects.exists())

    def test_region_access_and_command(self):
        for employee in (self.tech.employee, self.other_manager.employee):
            with self.assertRaises(CommandError):
                call_command("reconcile_service_finance", "--manager", employee.employee_id,
                             "--region", str(self.r.pk), "--since", str(self.month), "--apply")
        out = StringIO()
        call_command("reconcile_service_finance", "--manager", self.global_manager.employee.employee_id,
                     "--region", str(self.r.pk), "--since", str(self.month), stdout=out)
        self.assertIn("PREVIEW", out.getvalue())
        self.assertFalse(Entry.objects.exists())

    def test_command_preserves_active_transaction(self):
        from unittest.mock import patch
        from django.db import connection
        self.assertTrue(connection.in_atomic_block)
        args = ("--manager", self.manager.employee.employee_id,
                "--region", str(self.r.pk), "--since", str(self.month))
        with patch("finance.management.commands.reconcile_service_finance.close_old_connections") as cleanup:
            call_command("reconcile_service_finance", *args, stdout=StringIO())
            cleanup.assert_not_called()
            with self.assertRaisesMessage(CommandError, "standalone database connection"):
                call_command("reconcile_service_finance", *args, "--watch", stdout=StringIO())
            cleanup.assert_not_called()
        self.assertFalse(Entry.objects.exists())

    def test_closed_period(self):
        PeriodEvent.objects.create(region=self.r, month=self.month, closed=True,
                                   actor=self.manager, reason="QA")
        self.assertIn("closed", str(self.run_auto()))
        self.assertFalse(Entry.objects.exists())

    def test_actual_materials(self):
        report = w.InspectionReport.objects.create(job_equipment=self.machine,
            technician=self.tech.employee, inspected_at=self.now, status="approved")
        quote = w.Quotation.objects.create(job_equipment=self.machine, region=self.r,
            inspection_report=report, currency="SAR", number="TEST", status="approved",
            sent_at=self.now, expires_at=self.now+timedelta(days=1), decided_at=self.now)
        q = w.QuotationLine.objects.create(quotation=quote, category="part", quantity=2,
            description="Hose", internal_unit_cost=150, unit_price=250, line_total=500)
        item = w.CompletionWorkItem.objects.create(card=self.card, source_line=q,
            component="Hose", work_performed="Changed", action_taken="Replace", quantity_used=2)
        self.run_auto()
        self.assertFalse(Entry.objects.filter(kind="use").exists())
        self.create_entry("purchase", "BUY", quote_line=q.pk, quantity=3, supplier="QA",
                          unit_cost=100, freight=6, exception="QA")
        item.quantity_used = 4
        item.save(update_fields=["quantity_used"])
        self.run_auto()
        self.assertFalse(Entry.objects.filter(kind="use").exists())
        item.quantity_used = 2
        item.save(update_fields=["quantity_used"])
        self.run_auto()
        self.run_auto()
        self.assertEqual(Entry.objects.get(kind="use").amount, 204)
        self.create_entry("use", "DUP-USE", False, source=Entry.objects.get(kind="purchase").pk,
                          machine=self.machine.pk, quantity=1)
        self.assertEqual(self.summary()["Net profit"], 796)

    def test_labour_and_overlap(self):
        end = self.now - timedelta(days=1)
        start = end - timedelta(hours=3)
        from zoneinfo import ZoneInfo
        local = end.astimezone(ZoneInfo(self.r.timezone))
        if local.day == 1:
            start -= timedelta(days=1)
            end -= timedelta(days=1)
        month = end.astimezone(ZoneInfo(self.r.timezone)).date().replace(day=1)
        self.month = month
        self.create_entry("payroll", "PAY", employee=self.tech.employee.pk, basic=4800, date=month)
        data = dict(job_equipment=self.machine, technician=self.tech.employee, status="completed",
                    purpose="repair", scheduled_start=start, scheduled_end=end,
                    actual_arrival=start, actual_end=end)
        w.ServiceAppointment.objects.create(**data)
        self.run_auto()
        self.assertFalse(Entry.objects.filter(kind="labour").exists())
        second = w.ServiceAppointment.objects.create(**data)
        self.run_auto(hours=D("240"))
        self.assertFalse(Entry.objects.filter(kind="labour").exists())
        second.delete()
        self.run_auto(hours=D("240"))
        self.run_auto(hours=D("240"))
        self.assertEqual(Entry.objects.get(kind="labour").amount, 60)
        self.create_entry("labour", "DUP-LABOUR", False, source=Entry.objects.get(kind="payroll").pk,
                          date=month, machine=self.machine.pk, amount=60)

    def test_worker_region_and_job_report(self):
        from .statements import statement
        from .posting import active
        reconcile(self.manager, self.r.pk, self.month, apply=True)
        self.assertEqual(active(self.r).get().amount, 1000)
        result = statement(self.manager, self.r, self.month, self.today)
        jobs = next(table[2] for table in result["tables"] if table[0].startswith("Job profitability"))
        self.assertEqual(jobs[0][2:6], [0, 1000, 0, 1000])
        self.assertEqual(jobs[0][1], self.company.name)

    def test_same_reference_does_not_override_manual_allocation(self):
        self.create_entry("income", f"AUTO-INV-{self.invoice.pk}", amount=20, category="Other")
        self.assertIn("Reference already used", str(self.run_auto()))
        self.assertFalse(Entry.objects.filter(kind="earned").exists())

    def test_inspection_only_and_revised_card(self):
        self.card.version = 2
        self.card.save(update_fields=["version"])
        self.run_auto()
        self.assertFalse(Entry.objects.exists())
        self.card.delete()
        w.InspectionReport.objects.create(job_equipment=self.machine,
            technician=self.tech.employee, inspected_at=self.now, status="approved")
        w.ServiceAppointment.objects.create(job_equipment=self.machine,
            technician=self.tech.employee, status="completed", purpose="inspection",
            scheduled_start=self.now-timedelta(hours=1), scheduled_end=self.now)
        self.run_auto()
        self.assertEqual(Entry.objects.get().amount, 1000)

    def test_reversed_automatic_entry_is_not_recreated(self):
        self.run_auto()
        self.create_entry("reverse", "CORRECTION", source=Entry.objects.get().pk)
        self.run_auto()
        self.assertEqual(Entry.objects.count(), 2)
        self.assertEqual(self.summary()["Recognized revenue"], 0)
