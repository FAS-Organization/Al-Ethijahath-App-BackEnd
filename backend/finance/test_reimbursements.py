"""Payment method, automatic cash reference and regional reimbursement regressions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

from django.db import connection, connections, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature

from . import services, tests as base
from .forms import region_today
from .models import CashReimbursementSequence, Expense, Reimbursement
from .reporting import overview_rows


class ReimbursementFixtures:
    setUp = base.FinanceTests.setUp
    staff = base.FinanceTests.staff
    url = base.FinanceTests.url
    attach = base.FinanceTests.attach
    payload = base.FinanceTests.payload

    def approved_claim(self, user=None, manager=None, **changes):
        user = user or self.tech
        manager = manager or self.manager
        self.client.force_login(user)
        data = self.payload()
        data.update(incurred_on=region_today(user.employee.region).isoformat())
        data.update(changes)
        response = self.client.post(self.url("new"), data)
        self.assertEqual(response.status_code, 302)
        expense = Expense.objects.latest("pk")
        self.client.force_login(manager)
        response = self.client.post(self.url("detail", pk=expense.pk), {
            "action": "review", "decision": "approved", "reason": "Verified test claim",
        })
        self.assertEqual(response.status_code, 302)
        return expense

    def payment(self, expense, amount="50", method="cash", **changes):
        data = {
            "action": "reimburse", "amount": amount,
            "paid_on": region_today(expense.region).isoformat(),
            "payment_method": method, "token": str(uuid4()),
        }
        data.update(changes)
        return data

    def submit(self, expense, **changes):
        return self.client.post(self.url("detail", pk=expense.pk), self.payment(expense, **changes))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReimbursementTests(ReimbursementFixtures, TestCase):
    def test_cash_auto_reference_replay_overpayment_and_totals(self):
        expense = self.approved_claim()
        data = self.payment(expense, amount="100", reference="CLIENT MUST NOT CHOOSE")
        url = self.url("detail", pk=expense.pk)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        payment = expense.reimbursements.get()
        expected = f"{self.r.code}-CASH-{region_today(self.r).year}-000001"
        self.assertEqual(payment.reference, expected)
        self.assertEqual(payment.payment_method, "cash")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(expense.reimbursements.count(), 1)
        self.assertEqual(services.reimbursed(expense), Decimal("100"))
        self.assertEqual(self.submit(expense, amount="60").status_code, 200)
        self.assertEqual(expense.reimbursements.count(), 1)
        self.assertEqual(self.submit(expense, amount="50").status_code, 302)
        self.assertEqual(expense.reimbursements.latest("pk").reference, expected[:-6] + "000002")
        self.assertEqual(services.reimbursed(expense), Decimal("150"))
        self.assertEqual(CashReimbursementSequence.objects.get().next_number, 3)
        response = self.client.get(url)
        self.assertContains(response, "Reimbursed")
        self.assertContains(response, "Cash in hand")
        self.assertNotContains(response, "Record actual reimbursement")
        rows = overview_rows(self.manager, region_today(self.r), region_today(self.r))
        self.assertEqual(next(row for row in rows if row["currency"] == "SAR")["approved_expenses"], Decimal("150"))

    def test_bank_cheque_and_invalid_methods(self):
        expense = self.approved_claim()
        for method in ("", "legacy", "unknown", "bank_transfer", "cheque"):
            response = self.submit(expense, method=method)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(expense.reimbursements.count(), 0)
        self.assertEqual(self.submit(expense, method="bank_transfer", reference="BANK-123").status_code, 302)
        self.assertEqual(self.submit(expense, method="bank_transfer", reference="BANK-123").status_code, 200)
        self.assertEqual(self.submit(expense, method="cheque", reference="CHEQUE-456").status_code, 302)
        self.assertEqual(set(expense.reimbursements.values_list("payment_method", flat=True)), {"bank_transfer", "cheque"})
        self.assertEqual(CashReimbursementSequence.objects.count(), 0)

    def test_cash_sequences_across_claims_regions_and_years(self):
        first = self.approved_claim()
        self.assertEqual(self.submit(first).status_code, 302)
        second = self.approved_claim()
        self.assertEqual(self.submit(second).status_code, 302)
        year = region_today(self.r).year
        self.assertEqual(second.reimbursements.get().reference, f"{self.r.code}-CASH-{year}-000002")
        remote = self.staff("FIN-T-JED", "Technician", self.j)
        third = self.approved_claim(remote, self.other_manager)
        self.assertEqual(self.submit(third).status_code, 302)
        self.assertEqual(third.reimbursements.get().reference, f"{self.j.code}-CASH-{region_today(self.j).year}-000001")
        # Exercise a separate payment year with real past dates and no closed period.
        past = date(year - 1, 12, 31)
        fourth = self.approved_claim(incurred_on=past.isoformat())
        self.assertEqual(self.submit(fourth, paid_on=past.isoformat()).status_code, 302)
        self.assertEqual(fourth.reimbursements.get().reference, f"{self.r.code}-CASH-{past.year}-000001")

    def test_existing_reference_collision_and_database_uniqueness(self):
        expense = self.approved_claim()
        prefix = f"{self.r.code}-CASH-{region_today(self.r).year}-"
        # Simulates a payment captured before the method was introduced.
        Reimbursement.objects.create(
            expense=expense, amount=10, paid_on=region_today(self.r),
            payment_method="legacy", reference=prefix + "000001",
            token=uuid4(), recorded_by=self.manager,
        )
        self.assertEqual(self.submit(expense).status_code, 302)
        self.assertEqual(expense.reimbursements.latest("pk").reference, prefix + "000002")
        self.assertContains(self.client.get(self.url("detail", pk=expense.pk)), "Not recorded (previous payment)")
        other = self.approved_claim()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Reimbursement.objects.create(
                expense=other, amount=10, paid_on=region_today(self.r),
                payment_method="cash", reference=prefix + "000002",
                token=uuid4(), recorded_by=self.manager,
            )

    def test_register_search_permissions_and_employee_history(self):
        expense = self.approved_claim()
        self.submit(expense)
        ref = expense.reimbursements.get().reference
        j_user = self.staff("FIN-T-JED-2", "Technician", self.j)
        other = self.approved_claim(j_user, self.other_manager)
        self.submit(other)
        other_ref = other.reimbursements.get().reference
        path = self.url("reimbursements")
        self.client.force_login(self.manager)
        response = self.client.get(path, {"employee": self.tech.employee.employee_id, "reference": ref, "method": "cash", "start": region_today(self.r), "end": region_today(self.r)})
        self.assertContains(response, ref)
        self.assertNotContains(response, other_ref)
        self.assertEqual(self.client.get(path, {"reference": other_ref}).context["pagination"].paginator.count, 0)
        self.assertEqual(self.client.get(path, {"start": region_today(self.r) + timedelta(days=1)}).context["pagination"].paginator.count, 0)
        response = self.client.get(path, {"start": "invalid"})
        self.assertEqual(response.context["pagination"].paginator.count, 0)
        self.client.force_login(self.other_manager)
        self.assertNotContains(self.client.get(path), ref)
        self.assertContains(self.client.get(path), other_ref)
        self.assertEqual(self.submit(expense).status_code, 404)
        self.client.force_login(self.global_manager)
        self.assertContains(self.client.get(path), ref)
        self.assertContains(self.client.get(path), other_ref)
        self.client.force_login(self.tech)
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertContains(self.client.get(self.url("detail", pk=expense.pk)), ref)
        self.assertEqual(self.submit(expense).status_code, 403)
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(path).status_code, 403)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReimbursementLockTests(ReimbursementFixtures, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_managers_two_claims_unique_cash_references(self):
        first, second = self.approved_claim(), self.approved_claim()
        gate = Barrier(2)
        def run(args):
            expense, manager = args
            try:
                client = Client()
                client.force_login(manager)
                gate.wait(timeout=15)
                response = client.post(self.url("detail", pk=expense.pk), self.payment(expense))
                return response.status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(run, [(first, self.manager), (second, self.global_manager)])), [302, 302])
        refs = list(Reimbursement.objects.values_list("reference", flat=True))
        self.assertEqual(len(set(refs)), 2)
        self.assertEqual(CashReimbursementSequence.objects.get().next_number, 3)

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_managers_cannot_overpay_same_claim(self):
        expense = self.approved_claim()
        gate = Barrier(2)
        def run(manager):
            try:
                client = Client()
                client.force_login(manager)
                gate.wait(timeout=15)
                return client.post(self.url("detail", pk=expense.pk), self.payment(expense, amount="100")).status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(run, [self.manager, self.global_manager])), [200, 302])
        self.assertEqual(services.reimbursed(expense), Decimal("100"))
        self.assertEqual(CashReimbursementSequence.objects.get().next_number, 2)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ReimbursementMigrationTests(ReimbursementFixtures, TransactionTestCase):
    def test_0005_preserves_old_payment(self):
        expense = self.approved_claim()
        old = [("finance", "0004_alert_policy")]
        new = [("finance", "0005_reimbursement_payment_method")]
        executor = MigrationExecutor(connection)
        executor.migrate(old)
        try:
            historical = executor.loader.project_state(old).apps.get_model("finance", "Reimbursement")
            payment = historical.objects.create(
                expense_id=expense.pk, amount=Decimal("75.00"), paid_on=region_today(self.r),
                reference="QA-OLD-REFERENCE", token=uuid4(), recorded_by_id=self.manager.pk,
            )
            payment_pk = payment.pk
        finally:
            MigrationExecutor(connection).migrate(new)
        saved = Reimbursement.objects.get(pk=payment_pk)
        self.assertEqual(saved.reference, "QA-OLD-REFERENCE")
        self.assertEqual(saved.payment_method, "legacy")
        self.assertEqual(saved.amount, Decimal("75.00"))
        self.assertEqual(saved.recorded_by_id, self.manager.pk)
