"""Regression tests for FIN-UI-001, including the underlying dashboard totals."""
from datetime import datetime, time, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone

from web import models as w
from .models import Expense
from .forms import region_today
from .test_workspace import Fixtures
from . import tests as base


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OverviewDetailsTests(Fixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.job()
        self.today = region_today(self.r)
        self.now = datetime.combine(self.today, time(12), tzinfo=ZoneInfo(self.r.timezone))
        self.client.force_login(self.manager)

    def open(self, section="billing", user=None, **params):
        self.client.force_login(user or self.manager)
        return self.client.get(
            self.url("overview"),
            {"start": self.today, "end": self.today, "section": section, **params},
        )

    def invoice_for(self, region, customer, label, issue_date=None, status="issued", amount=100):
        company = w.CustomerCompany.objects.create(
            account_holder=customer, region=region, name=label + " Customer",
            contact_name="QA", contact_email=customer.email,
        )
        site = w.CustomerSite.objects.create(
            company=company, region=region, name="QA site", address="QA",
        )
        job = w.ServiceJob.objects.create(
            company=company, site=site, region=region, job_type="service", description="QA",
        )
        return w.Invoice.objects.create(
            company=company, job=job, region=region, currency=region.currency,
            number=label, subtotal=amount, total=amount,
            issued_at=timezone.now() if status=="issued" else None,
            issue_date=issue_date or self.today, due_date=issue_date or self.today,
            status=status,
        )

    def invoice_copy(self, number, amount=100, when=None, status="issued"):
        date = when or self.today
        return w.Invoice.objects.create(
            company=self.company, job=self.service, region=self.r, currency="SAR",
            number=number, subtotal=amount, total=amount, issue_date=date, due_date=date,
            issued_at=timezone.now() if status=="issued" else None, status=status,
        )

    def test_invoice_customer_and_exact_period_vs_lifetime_totals(self):
        # Base fixture: an issued invoice of 1150 including 150 tax.
        old_day = self.today - timedelta(days=5)
        old = self.invoice_copy("OLDER-INVOICE", 600, when=old_day)
        w.Payment.objects.create(invoice=old, amount=100,
                                 paid_at=self.now-timedelta(days=2), method="cash")
        current_payment = w.Payment.objects.create(invoice=old, amount=200, paid_at=self.now, method="cash")
        credit = w.CreditNote.objects.create(invoice=old, number="DETAIL-CREDIT", amount=50, reason="QA")
        self.invoice_copy("DRAFT-NOT-INCLUDED", 900, status="draft")
        self.invoice_copy("VOID-NOT-INCLUDED", 900, status="void")
        res = self.open()
        self.assertEqual(res.status_code,200)
        rows={x.number:x for x in res.context["records"]}
        self.assertEqual(set(rows),{old.number,self.invoice.number})
        self.assertEqual(rows[old.number].total_paid,D("300"))
        self.assertEqual(rows[old.number].period_paid,D("200"))
        self.assertEqual(rows[old.number].total_credited,D("50"))
        self.assertEqual(rows[old.number].current_balance,D("250"))
        self.assertFalse(rows[old.number].billed_in_period)
        self.assertContains(res,self.company.name)
        self.assertContains(res,"Issued outside selected dates")
        sar=res.context["rows"][0]
        self.assertEqual(sar["billed"],D("1150"))
        self.assertEqual(sar["collected"],D("200"))
        self.assertEqual(sar["credits"],D("50"))
        self.assertEqual(sar["receivable"],D("1400"))
        self.assertEqual([x.pk for x in self.open("payments").context["records"]],[current_payment.pk])
        self.assertEqual([x.pk for x in self.open("credits").context["records"]],[credit.pk])

    def test_expense_and_charge_sections_match_their_totals(self):
        claim=base.FinanceTests.claim(self,receipt=True)
        base.FinanceTests.decision(self,claim,"approved")
        published=w.PendingServiceCharge.objects.create(
            job_equipment=self.machine,amount=150,description="Visible QA charge",published_at=timezone.now(),
        )
        w.PendingServiceCharge.objects.create(
            job_equipment=self.machine,amount=777,description="Unpublished QA charge"
        )
        w.PendingServiceCharge.objects.create(
            job_equipment=self.machine,amount=888,description="Settled QA charge",
            published_at=timezone.now(),settled_offline_at=timezone.now(),
        )
        response=self.open("expenses")
        self.assertEqual([x.pk for x in response.context["records"]],[claim.pk])
        self.assertContains(response,self.tech.employee.employee_id)
        self.assertContains(response,self.url("detail",pk=claim.pk))
        self.assertEqual(response.context["rows"][0]["approved_expenses"],D("150"))
        response=self.open("charges")
        self.assertEqual([x.pk for x in response.context["records"]],[published.pk])
        self.assertContains(response,"Visible QA charge")
        self.assertNotContains(response,"Unpublished QA charge")
        self.assertNotContains(response,"Settled QA charge")
        self.assertEqual(response.context["rows"][0]["pending"],D("150"))

    def test_regional_and_nonmanager_access_across_every_section(self):
        customer=w.User.objects.create_user("other-qa-customer@example.test","QA-only",
                                            is_active=True,account_status="active")
        jinvoice=self.invoice_for(self.j,customer,"JED-PRIVATE",amount=987)
        w.Payment.objects.create(invoice=jinvoice,amount=30,method="cash",paid_at=self.now)
        w.CreditNote.objects.create(invoice=jinvoice,number="JED-CREDIT",reason="QA",amount=10)
        jtech=self.staff("JED-QA-TECH","Technician",self.j)
        self.client.force_login(jtech)
        payload=self.payload()
        payload.update(incurred_on=region_today(self.j),description="JED-PRIVATE-EXPENSE")
        self.assertEqual(self.client.post(self.url("new"),payload).status_code,302)
        equipment=w.Equipment.objects.create(
            company=jinvoice.company,current_site=jinvoice.job.site,
            equipment_type=w.EquipmentType.objects.create(name="Jeddah QA forklift")
        )
        machine=w.JobEquipment.objects.create(job=jinvoice.job,equipment=equipment,suffix="A")
        w.PendingServiceCharge.objects.create(job_equipment=machine,description="JED-PRIVATE-CHARGE",
                                              amount=45,published_at=timezone.now())
        for section in ("billing","payments","credits","expenses","charges"):
            with self.subTest(section=section):
                riyadh=self.open(section)
                self.assertEqual(riyadh.status_code,200)
                self.assertNotContains(riyadh,"JED-PRIVATE")
                self.assertNotContains(riyadh,"JED-QA-TECH")
                self.assertNotContains(riyadh,"JED-CREDIT")
                global_view=self.open(section,user=self.global_manager,region=self.j.pk)
                self.assertEqual(global_view.context["records"].paginator.count,1)
                self.assertEqual(global_view.context["region_label"],self.j.name)
                denied=self.open(section,region=self.j.pk)
                self.assertFalse(denied.context["form"].is_valid())
                self.assertIsNone(denied.context["records"])
                self.assertEqual(denied.context["rows"],[])
                for user in [self.tech,self.admin_user]:
                    self.assertEqual(self.open(section,user=user).status_code,403)

    def test_pagination_and_safe_tab_parameter(self):
        for i in range(16):
            self.invoice_copy(f"PAGINATION-{i}")
        res=self.open("billing",region=self.r.pk)
        self.assertEqual(res.context["records"].paginator.count,17)
        self.assertEqual(len(res.context["records"]),15)
        self.assertContains(res,"page=2")
        next_page=self.open("billing",region=self.r.pk,page=2)
        self.assertEqual(len(next_page.context["records"]),2)
        self.assertIn(f"region={self.r.pk}",next_page.context["filter_query"])
        self.assertEqual(self.open("not-a-tab").context["section"],"billing")
        self.assertEqual(self.open("billing",start=self.today+timedelta(days=1)).context["rows"],[])
        default=self.client.get(self.url("overview"),{"section":"payments"})
        self.assertTrue(default.context["form"].is_valid())
        self.assertEqual(default.context["section"],"payments")
