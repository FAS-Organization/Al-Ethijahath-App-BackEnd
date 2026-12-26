from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth.models import Group
from unittest import skipUnless

from . import models as m


@skipUnless(settings.STAFF_UNFOLD_ENABLED, "Unfold trial disabled")
class StaffDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("configure_portal_roles", verbosity=0)
        cls.root = m.User.objects.create_superuser("dashboard-root@example.invalid", "Test!123")
        cls.r = m.Region.objects.get(name="Riyadh")
        cls.j = m.Region.objects.get(name="Jeddah")
        cls.manager = m.User.objects.create_user("dashboard-manager@example.invalid", "Test!123",
                                                 is_staff=True, is_active=True, account_status="active")
        cls.manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=cls.manager, region=cls.r, employee_id="DASH-M")
        cls.tech = m.User.objects.create_user("dashboard-tech@example.invalid", "Test!123",
                                              is_staff=True, is_active=True, account_status="active")
        cls.tech.groups.add(Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(user=cls.tech, region=cls.r, employee_id="DASH-T")
        equipment_type = m.EquipmentType.objects.create(name="Dashboard forklift")
        cls.machines = []
        for number, region in enumerate((cls.r, cls.r, cls.j), 1):
            owner = m.User.objects.create_user(f"dash-customer-{number}@example.invalid", "Test!123")
            company = m.CustomerCompany.objects.create(
                name=f"Dashboard customer {number}", region=region, account_holder=owner)
            site = m.CustomerSite.objects.create(company=company, region=region, name=f"Site {number}")
            equipment = m.Equipment.objects.create(company=company, current_site=site,
                                                    equipment_type=equipment_type, brand="Demo")
            job = m.ServiceJob.objects.create(company=company, site=site, region=region,
                                             job_type="service", description="Test service", status="open")
            cls.machines.append(m.JobEquipment.objects.create(
                job=job, equipment=equipment, suffix="A",
                assigned_technician=tech if number == 1 else None))
        cls.owner = owner

    def workspace(self, obj):
        return reverse("staff-service-workspace", args=[obj.pk])

    def test_superuser_dashboard_and_all_workspaces(self):
        self.client.force_login(self.root)
        page = self.client.get(reverse("admin:index"))
        self.assertContains(page, "Operations overview")
        self.assertContains(page, 'id="staff-bell"', count=1)
        self.assertContains(page, "staff-dashboard.css")
        for machine in self.machines:
            self.assertContains(page, self.workspace(machine))
            view = self.client.get(self.workspace(machine))
            self.assertContains(view, "Generated documents")
            self.assertContains(view, "Inspection reports")
        self.assertContains(page, "Dashboard customer 3")

    def test_manager_region_and_technician_assignment_restrictions(self):
        for user, allowed, blocked in (
            (self.manager, self.machines[:2], self.machines[2:]),
            (self.tech, self.machines[:1], self.machines[1:]),
        ):
            with self.subTest(user=user.email):
                self.client.force_login(user)
                page = self.client.get(reverse("admin:index"))
                for obj in allowed:
                    self.assertContains(page, self.workspace(obj))
                    self.assertEqual(self.client.get(self.workspace(obj)).status_code, 200)
                for obj in blocked:
                    self.assertNotContains(page, self.workspace(obj))
                    self.assertEqual(self.client.get(self.workspace(obj)).status_code, 404)
                if user == self.tech:
                    self.assertNotContains(page, reverse("admin:web_quotation_changelist"))
                    self.assertNotContains(self.client.get(self.workspace(allowed[0])),
                                           "Invoices for this job")

    def test_customer_and_anonymous_cannot_open_workspace(self):
        browser = Client()
        self.assertEqual(browser.get(self.workspace(self.machines[0])).status_code, 302)
        browser.force_login(self.owner)
        self.assertEqual(browser.get(self.workspace(self.machines[0])).status_code, 302)

    def test_workspace_is_read_only(self):
        self.client.force_login(self.root)
        self.assertEqual(self.client.post(self.workspace(self.machines[0]), {}).status_code, 405)

    def test_staff_login_returns_to_admin_and_safe_next(self):
        login = reverse("admin:login")
        credentials = {"username": self.root.email, "password": "Test!123"}
        self.assertContains(self.client.get(login), 'name="next"')
        for target, expected in (("", reverse("admin:index")),
                                 (self.workspace(self.machines[0]), self.workspace(self.machines[0])),
                                 ("https://example.invalid/", reverse("admin:index"))):
            with self.subTest(target=target):
                self.client.logout()
                response = self.client.post(login, dict(credentials, next=target))
                self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_branded_login_renders_assets_and_preserves_csrf(self):
        from django.contrib.staticfiles import finders
        from django.templatetags.static import static

        login = reverse("admin:login")
        browser = Client(enforce_csrf_checks=True)
        page = browser.get(login)
        self.assertContains(page, "Welcome back.")
        self.assertContains(page, 'id="login-form"')
        self.assertContains(page, 'name="csrfmiddlewaretoken"')
        for asset in ("web/staff-login.css", "web/staff-login.js",
                      "web/staff-login-forklift.webp", "web/staff-logo.png"):
            self.assertIsNotNone(finders.find(asset))
            self.assertContains(page, static(asset))
        credentials = {"username": self.manager.email, "password": "Test!123"}
        self.assertEqual(browser.post(login, credentials).status_code, 403)
        token = browser.cookies["csrftoken"].value
        invalid = browser.post(login, {
            **credentials, "password": "not-the-correct-password", "csrfmiddlewaretoken": token,
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertTrue(invalid.context["form"].non_field_errors())
        self.assertContains(invalid, 'role="alert"')
        self.assertNotContains(invalid, "not-the-correct-password")
        self.assertNotIn("_auth_user_id", browser.session)
        valid = browser.post(login, {**credentials, "csrfmiddlewaretoken": token})
        self.assertRedirects(valid, reverse("admin:index"), fetch_redirect_response=False)

    def test_active_customer_still_cannot_sign_in_to_staff_admin(self):
        self.owner.is_active = True
        self.owner.account_status = "active"
        self.owner.save(update_fields=["is_active", "account_status"])
        page = self.client.post(reverse("admin:login"), {
            "username": self.owner.email, "password": "Test!123",
        })
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context["form"].non_field_errors())
        self.assertNotIn("_auth_user_id", self.client.session)
