from html.parser import HTMLParser

from django.test import TestCase
from django.urls import reverse

from .models import AMCContract, Equipment, ServiceJob, User


class AdminElements(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.by_id = {}
        self.feed(response.content.decode(response.charset))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.by_id.setdefault(attrs["id"], []).append(attrs)


class AdminAccessibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("access-root@example.com", "Synthetic!123")

    def setUp(self):
        self.client.force_login(self.root)

    def test_upload_inputs_are_named_on_add_forms(self):
        for model, field, label in (
            (Equipment, "photo", "Equipment photo"),
            (AMCContract, "contract_file", "AMC contract file"),
            (ServiceJob, "request_photo", "Service request photo"),
        ):
            with self.subTest(field=field):
                page = self.client.get(reverse(f"admin:web_{model._meta.model_name}_add"))
                self.assertEqual(page.status_code, 200)
                inputs = AdminElements(page).by_id.get(f"id_{field}", [])
                self.assertEqual(len(inputs), 1)
                self.assertEqual(inputs[0]["type"], "file")
                self.assertEqual(inputs[0].get("aria-label"), label)

    def test_password_summary_references_one_visible_help_message(self):
        for password in ("Synthetic!123", None):
            with self.subTest(usable=password is not None):
                user = User.objects.create_user(f"user-{int(password is None)}@example.com", password)
                page = self.client.get(reverse("admin:web_user_change", args=[user.pk]))
                self.assertEqual(page.status_code, 200)
                elements = AdminElements(page).by_id
                summary = elements["id_password"][0]
                self.assertIn("id_password_helptext", summary.get("aria-describedby", "").split())
                self.assertEqual(len(elements.get("id_password_helptext", [])), 1)
                self.assertNotIn("hidden", elements["id_password_helptext"][0])
                self.assertTrue(page.context["adminform"].form.fields["password"].disabled)
