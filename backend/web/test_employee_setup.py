from django.contrib.messages import WARNING, get_messages
from django.test import TestCase
from django.urls import reverse

from .models import EmployeeProfile, Region, User


class EmployeeSetupTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser(
            "root@example.invalid", is_active=True, account_status="active"
        )
        self.client.force_login(self.root)
        self.users = reverse("admin:web_user_changelist")

    def test_new_staff_warning_and_prefilled_profile(self):
        email = "staff@example.invalid"
        response = self.client.post(reverse("admin:web_user_add"), {
            "email": email, "password1": "Test-only!4839", "password2": "Test-only!4839",
            "account_status": "active", "is_active": "on", "is_staff": "on", "_save": "Save",
        })
        self.assertEqual(response.status_code, 302)
        staff = User.objects.get(email=email)
        link = reverse("admin:web_employeeprofile_add", query={"user": staff.pk})
        warnings = [str(m) for m in get_messages(response.wsgi_request) if m.level == WARNING]
        self.assertIn(link, " ".join(warnings))
        self.assertContains(self.client.get(self.users), link)
        form = self.client.get(link).context["adminform"].form
        self.assertEqual(str(form["user"].value()), str(staff.pk))
        region = Region.objects.create(name="Profile test", code="QA-PROFILE", currency="SAR")
        EmployeeProfile.objects.create(
            user=staff, employee_id="T006", region=region, job_title="Technician"
        )
        self.assertNotContains(self.client.get(self.users), link)

    def test_exempt_users_and_staff_permissions(self):
        User.objects.create_user("inactive@example.invalid", is_staff=True)
        User.objects.create_user("customer@example.invalid", is_active=True, account_status="active")
        self.assertNotContains(self.client.get(self.users), "Create employee profile")
        staff = User.objects.create_user(
            "tech@example.invalid", is_staff=True, is_active=True, account_status="active"
        )
        self.client.force_login(staff)
        self.assertEqual(self.client.get(self.users).status_code, 403)

    def test_profile_choices_and_duplicate_submission(self):
        staff = User.objects.create_user("available@example.invalid", is_staff=True)
        linked = User.objects.create_user("linked@example.invalid", is_staff=True)
        User.objects.create_user("customer@example.invalid")
        profile = EmployeeProfile.objects.create(
            user=linked, employee_id="QA42", job_title="Admin", global_scope=True
        )
        url = reverse("admin:web_employeeprofile_add")
        choices = str(self.client.get(url).context["adminform"].form["user"])
        self.assertIn("available@example.invalid — No employee profile (inactive)", choices)
        self.assertNotIn("customer@example.invalid", choices)
        self.assertInHTML(
            f'<option value="{linked.pk}" disabled>linked@example.invalid — Already linked to QA42 (inactive)</option>',
            choices,
        )
        self.assertLess(choices.index(staff.email), choices.index(linked.email))
        response = self.client.post(url, {
            "user": linked.pk, "employee_id": "QA43", "job_title": "Admin", "global_scope": "on",
        })
        self.assertFormError(response.context["adminform"].form, "user",
                             "This user already has an employee profile.")
        linked.is_staff = False
        linked.save()
        edit = reverse("admin:web_employeeprofile_change", args=[profile.pk])
        form = self.client.get(edit).context["adminform"].form
        self.assertInHTML(
            f'<option value="{linked.pk}" selected>linked@example.invalid — Current profile (inactive)</option>',
            str(form["user"]),
        )
        self.assertEqual(form.fields["user"].clean(linked.pk), linked)
