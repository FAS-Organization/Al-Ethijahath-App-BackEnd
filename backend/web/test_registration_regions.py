from io import StringIO
from itertools import count

from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from . import models as m


class RegistrationRegionTests(TestCase):
    client_ids = count(1)
    regions_url = "/api/v1/auth/regions/"
    register_url = "/api/v1/auth/register/"

    @classmethod
    def setUpTestData(cls):
        call_command("configure_portal_roles", stdout=StringIO())
        cls.dubai = m.Region.objects.create(
            name="Dubai", code="DXB", currency="AED", timezone="Asia/Dubai",
            bank_details="Private test bank details",
        )
        cls.other = m.Region.objects.create(name="Jubail", code="JBL", currency="SAR")
        cls.closed = m.Region.objects.create(
            name="Khobar", code="KHB", currency="SAR", is_active=False,
        )

    def setUp(self):
        self.api = APIClient()

    def register(self, **selection):
        # Separate synthetic clients from the suite's other registration throttle keys.
        address = f"192.0.2.{next(self.client_ids)}"
        return self.api.post(self.register_url, {
            "fullName": "Test Owner", "companyName": "Test Workshop",
            "email": "workshop@example.test", "phone": "0500000000",
            "password": "Synthetic!Workshop-7294", **selection,
        }, format="json", REMOTE_ADDR=address)

    def staff(self, key, region, role):
        user = m.User.objects.create_user(
            f"{key}@example.test", is_active=True, account_status="active", is_staff=True,
        )
        m.EmployeeProfile.objects.create(
            user=user, employee_id=key, region=region, global_scope=region is None, job_title=role,
        )
        user.groups.add(Group.objects.get(name=role))
        return user

    def test_region_created_in_admin_appears_on_next_public_request(self):
        self.client.force_login(m.User.objects.create_superuser("creator@example.test"))
        response = self.client.post("/admin/web/region/add/", {
            "name": "Doha", "code": "DOH", "currency": "QAR",
            "timezone": "Asia/Qatar", "is_active": "on", "_save": "Save",
        })
        self.assertEqual(response.status_code, 302)
        region = m.Region.objects.get(code="DOH")
        self.assertIn({"id": region.pk, "name": "Doha", "code": "DOH"},
                      self.api.get(self.regions_url).json())

    def test_catalogue_follows_activation_and_only_exposes_public_fields(self):
        def catalogue():
            response = self.api.get(self.regions_url)
            self.assertEqual(response.status_code, 200)
            return response.json()

        expected = list(m.Region.objects.filter(is_active=True).order_by("name").values("id", "name", "code"))
        self.assertEqual(catalogue(), expected)
        row = {"id": self.closed.pk, "name": "Khobar", "code": "KHB"}
        self.assertNotIn(row, expected)
        self.closed.is_active = True
        self.closed.save(update_fields=["is_active"])
        self.assertIn(row, catalogue())
        self.closed.is_active = False
        self.closed.save(update_fields=["is_active"])
        self.assertNotIn(row, catalogue())

    def test_international_signup_keeps_approval_and_regional_notifications(self):
        manager = self.staff("local", self.dubai, "Manager")
        remote = self.staff("remote", self.other, "Admin")
        response = self.register(regionId=self.dubai.pk)
        self.assertEqual(response.status_code, 201)
        user = m.User.objects.get(email="workshop@example.test")
        self.assertEqual(user.account_status, "pending_approval")
        self.assertFalse(user.is_active)
        self.assertFalse(user.is_staff)
        company = user.customer_company
        self.assertEqual(company.region_id, self.dubai.pk)
        self.assertEqual(company.sites.get().region_id, self.dubai.pk)
        notes = m.Notification.objects.filter(event_type="customer_registered")
        self.assertTrue(notes.filter(recipient=manager).exists())
        self.assertFalse(notes.filter(recipient=remote).exists())

    def test_stale_or_unknown_id_cannot_fall_back_to_an_active_name(self):
        self.assertIn(self.dubai.pk, [r["id"] for r in self.api.get(self.regions_url).json()])
        self.dubai.is_active = False
        self.dubai.save(update_fields=["is_active"])
        for pk in (self.dubai.pk, self.closed.pk, self.closed.pk + 10000, None):
            with self.subTest(pk=pk):
                response = self.register(regionId=pk, region="Jubail")
                self.assertEqual(response.status_code, 400)
                self.assertIn("regionId", response.json()["errors"])
        self.assertFalse(m.User.objects.filter(email="workshop@example.test").exists())

    def test_invalid_input_cannot_create_or_reactivate_a_region(self):
        before = list(m.Region.objects.order_by("pk").values())
        for selection in (
            {"region": "Khobar"}, {"region": "Unknown City"},
            {"region": {"name": "New City", "is_active": True}},
            {"regionId": True}, {"regionId": self.dubai.pk + 0.5},
        ):
            with self.subTest(selection=selection):
                self.assertEqual(self.register(**selection).status_code, 400)
        self.assertEqual(list(m.Region.objects.order_by("pk").values()), before)
        self.assertFalse(m.User.objects.filter(email="workshop@example.test").exists())

    def test_name_lookup_and_existing_company_survive_deactivation_and_repeat_signup(self):
        self.assertEqual(self.register(region=" dubai ").status_code, 201)
        company = m.CustomerCompany.objects.get(account_holder__email="workshop@example.test")
        site = company.sites.get()
        self.dubai.is_active = False
        self.dubai.save(update_fields=["is_active"])
        self.assertEqual(self.register(regionId=str(self.other.pk)).status_code, 201)
        company.refresh_from_db()
        site.refresh_from_db()
        self.assertEqual(company.region_id, self.dubai.pk)
        self.assertEqual(site.region_id, self.dubai.pk)

    def test_customer_cannot_write_regions_via_api_or_signup_payload(self):
        before = list(m.Region.objects.order_by("pk").values())
        attempted = {"id": self.dubai.pk, "name": "Renamed", "code": "NEW", "is_active": False}
        self.assertEqual(self.register(regionId=self.dubai.pk, region=attempted).status_code, 201)
        user = m.User.objects.get(email="workshop@example.test")
        user.account_status = "active"
        user.is_active = True
        user.save(update_fields=["account_status", "is_active"])
        self.api.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                response = getattr(self.api, method)(self.regions_url, attempted, format="json")
                self.assertEqual(response.status_code, 405)
        self.assertEqual(list(m.Region.objects.order_by("pk").values()), before)

    def test_only_superusers_can_manage_regions_and_staff_views_remain_scoped(self):
        model_admin = admin.site._registry[m.Region]
        request = RequestFactory().get("/admin/web/region/")
        request.user = self.staff("manager", self.dubai, "Manager")
        self.assertTrue(model_admin.has_view_permission(request, self.dubai))
        self.assertEqual(list(model_admin.get_queryset(request)), [self.dubai])
        global_admin = self.staff("global", None, "Admin")
        global_admin.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="web", content_type__model="region",
            codename__in=["add_region", "change_region", "delete_region"],
        ))
        request.user = global_admin
        self.assertTrue(model_admin.has_view_permission(request, self.other))
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, self.dubai))
        self.assertFalse(model_admin.has_delete_permission(request, self.dubai))
        request.user = m.User.objects.create_superuser("root@example.test")
        self.assertTrue(model_admin.has_add_permission(request))
        self.assertTrue(model_admin.has_change_permission(request, self.dubai))
        self.assertTrue(model_admin.has_delete_permission(request, self.dubai))
