from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from . import models as m, test_portal as fixtures
from .amc_eligibility import local_day


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AMCEligibilityTests(APITestCase):
    company = fixtures.PortalTests.company
    job = fixtures.PortalTests.job
    post = fixtures.PortalTests.post

    def setUp(self):
        fixtures.PortalTests.setUp(self)
        self.today = local_day(self.r)
        self.browser = Client()
        self.browser.force_login(self.staff)

    def coverage(self, equipment, number, days=7, status="active", active=True):
        contract = m.AMCContract.objects.create(
            company=equipment.company, contract_number=number, status=status,
            start_date=self.today - timedelta(days=20), end_date=self.today + timedelta(days=days),
        )
        return m.AMCEquipmentCoverage.objects.create(
            contract=contract, equipment=equipment, internal_reference=number,
            start_date=contract.start_date, end_date=contract.end_date, is_active=active,
            next_service_due_date=self.today,
        )

    def equipment(self, site=None, retired=False):
        return m.Equipment.objects.create(
            company=self.co, current_site=site or self.site, equipment_type=self.e.equipment_type,
            is_retired=retired,
        )

    def amc_job(self, **kwargs):
        obj = m.ServiceJob(company=self.co, site=self.site, region=self.r,
                           job_type="amc", description="Maintenance", **kwargs)
        obj.full_clean()
        obj.save()
        return obj

    def choices(self, model, **params):
        page = self.browser.get(reverse("admin:web_" + model + "_add"),
                                {"choice_" + k: v for k, v in params.items()})
        self.assertEqual(page.status_code, 200)
        return page.context["adminform"].form

    def test_parent_form_filters_and_requires_coverage(self):
        other_site = m.CustomerSite.objects.create(company=self.co, region=self.r, name="Other site")
        self.assertFalse(self.choices("servicejob", job_type="amc").fields["company"].queryset.exists())
        with self.assertRaises(ValidationError):
            self.amc_job()
        self.coverage(self.e, "ACTIVE")
        form = self.choices("servicejob", job_type="amc", company=self.co.pk)
        self.assertEqual(list(form.fields["company"].queryset), [self.co])
        self.assertEqual(list(form.fields["site"].queryset), [self.site])
        ordinary = self.choices("servicejob", job_type="service", company=self.co.pk)
        self.assertIn(self.co2, ordinary.fields["company"].queryset)
        self.assertIn(other_site, ordinary.fields["site"].queryset)
        self.assertFalse(self.choices("servicejob", job_type="amc",
            requested_date=self.today + timedelta(days=8)).fields["company"].queryset.exists())
        bad = m.ServiceJob(company=self.co, site=other_site, region=self.r,
                           job_type="amc", description="Wrong site")
        with self.assertRaises(ValidationError):
            bad.full_clean()
        page = self.browser.get(reverse("admin:web_servicejob_add"))
        self.assertLess(page.content.index(b'id="id_job_type"'), page.content.index(b'id="id_company"'))

    def test_independent_contracts_and_auto_link(self):
        c1 = self.coverage(self.e, "ONE")
        e2 = self.equipment()
        c2 = self.coverage(e2, "TWO")
        expired = self.equipment()
        self.coverage(expired, "EXPIRED", days=-1)
        inactive = self.equipment()
        self.coverage(inactive, "INACTIVE", active=False)
        retired = self.equipment(retired=True)
        self.coverage(retired, "RETIRED")
        site = m.CustomerSite.objects.create(company=self.co, region=self.r, name="Other")
        elsewhere = self.equipment(site)
        self.coverage(elsewhere, "ELSEWHERE")
        uncovered = self.equipment()
        job = self.amc_job()
        form = self.choices("jobequipment", job=job.pk, equipment=self.e.pk)
        self.assertCountEqual(form.fields["equipment"].queryset, [self.e, e2])
        self.assertEqual(list(form.fields["amc_coverage"].queryset), [c1])
        response = self.browser.post(reverse("admin:web_jobequipment_add"), {
            "job": job.pk, "equipment": self.e.pk, "suffix": "A", "status": "not_started",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        first = m.JobEquipment.objects.get(job=job, suffix="A")
        self.assertEqual(first.amc_coverage, c1)
        second = m.JobEquipment(job=job, equipment=e2, suffix="B", amc_coverage=c2)
        second.full_clean()
        second.save()
        self.assertNotEqual(first.amc_coverage.contract, second.amc_coverage.contract)
        for machine in (expired, inactive, retired, elsewhere, uncovered):
            with self.subTest(machine=machine.pk), self.assertRaises(ValidationError):
                m.JobEquipment(job=job, equipment=machine, suffix="C").full_clean()
        with self.assertRaises(ValidationError):
            m.JobEquipment(job=self.job(), equipment=elsewhere, suffix="A").full_clean()
        c3 = self.coverage(uncovered, "THREE")
        self.coverage(uncovered, "FOUR")
        obj = m.JobEquipment(job=job, equipment=uncovered, suffix="C")
        with self.assertRaises(ValidationError):
            obj.full_clean()
        obj.amc_coverage = c3
        obj.full_clean()

    def test_dates_dispatch_and_customer_rescheduling(self):
        c = self.coverage(self.e, "VISIT", days=5)
        job = self.amc_job()
        machine = m.JobEquipment.objects.create(job=job, equipment=self.e, suffix="A", amc_coverage=c)
        start = (timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        visit = m.ServiceAppointment(job_equipment=machine, purpose="maintenance",
                                     scheduled_start=start, scheduled_end=start + timedelta(hours=1))
        visit.full_clean()
        visit.save()
        job.requested_date = self.today + timedelta(days=6)
        with self.assertRaises(ValidationError):
            job.full_clean()
        visit.scheduled_end = start + timedelta(days=7)
        with self.assertRaises(ValidationError):
            visit.full_clean()
        visit.refresh_from_db()
        late = start + timedelta(days=10)
        req = self.post(fixtures.C + f"appointments/{visit.pk}/reschedule/",
                        {"date": str(late.date()), "reason": "Site closed"}, 201)
        self.client.force_authenticate(self.staff)
        url = fixtures.S + f"reschedules/{req['id']}/review/"
        self.post(url, {"action": "alternative", "date": str(late.date())}, 400)
        self.post(url, {"action": "confirm", "start": late.isoformat(),
                        "end": (late + timedelta(hours=1)).isoformat()}, 400)
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, start)
        self.post(url, {"action": "reject", "notes": "Outside contract"})
        c.is_active = False
        c.save(update_fields=["is_active"])
        self.post(fixtures.S + f"services/{machine.pk}/assign/",
                  {"technician_id": 1, "purpose": "repair"}, 400)
        self.assertFalse(m.JobAssignment.objects.filter(job_equipment=machine).exists())
        c.refresh_from_db()
        self.assertEqual(c.next_service_due_date, self.today)
        # Historical job edits and cancellation of invalid future visits remain possible.
        job.refresh_from_db()
        job.description = "Historical description correction"
        job.full_clean()
        visit.status = "cancelled"
        visit.full_clean()

    def test_valid_dispatch_and_regional_overnight_boundary(self):
        c = self.coverage(self.e, "NIGHT", days=5)
        job = self.amc_job()
        machine = m.JobEquipment.objects.create(job=job, equipment=self.e, suffix="A", amc_coverage=c)
        zone = ZoneInfo(self.r.timezone)
        start = datetime.combine(c.end_date, time(22), tzinfo=zone)
        visit = m.ServiceAppointment(job_equipment=machine, purpose="maintenance",
                                     scheduled_start=start, scheduled_end=start + timedelta(hours=1))
        visit.full_clean()
        visit.save()
        visit.scheduled_end = start + timedelta(hours=3)
        with self.assertRaises(ValidationError):
            visit.full_clean()
        tech_user = m.User.objects.create_user("amc-tech@example.com", "Test-462!word",
                                               is_active=True, is_staff=True, account_status="active")
        tech_user.groups.add(Group.objects.get_or_create(name="Technician")[0])
        tech_user.user_permissions.add(Permission.objects.get(content_type__app_label="web",
                                                              codename="respond_to_assignment"))
        tech = m.EmployeeProfile.objects.create(user=tech_user, region=self.r, employee_id="AMC-T",
                                               job_title="Technician")
        self.client.force_authenticate(self.staff)
        row = self.post(fixtures.S + f"services/{machine.pk}/assign/",
                        {"technician_id": tech.pk, "purpose": "repair"}, 201)
        self.assertTrue(m.JobAssignment.objects.filter(pk=row["id"], job_equipment=machine).exists())
        c.is_active = False
        c.save(update_fields=["is_active"])
        self.client.force_authenticate(tech_user)
        # Changes after dispatch must not allow invalid work to be accepted.
        self.post(fixtures.S + f"assignments/{row['id']}/respond/", {"status": "accepted"}, 400)

    def test_coverage_admin_search_and_ordinary_service_request(self):
        c = self.coverage(self.e, "AMC-SEARCH")
        other = self.equipment()
        page = self.browser.get(reverse("admin:web_amcequipmentcoverage_changelist"), {"q": "AMC-SEARCH"})
        self.assertContains(page, "Current site")
        self.assertContains(page, "Eligible today")
        self.assertEqual(list(page.context["cl"].result_list), [c])
        self.post(fixtures.C + "service-requests/", {
            "site_id": self.site.pk, "equipment_ids": [self.e.pk, other.pk],
            "description": "Breakdown outside routine maintenance",
        }, 201)
        job = m.ServiceJob.objects.latest("pk")
        self.assertEqual(job.job_type, "service")
        self.assertCountEqual(job.machines.values_list("equipment_id", flat=True), [self.e.pk, other.pk])
