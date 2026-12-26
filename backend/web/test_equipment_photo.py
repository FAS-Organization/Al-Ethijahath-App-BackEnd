import tempfile
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from PIL import Image
from rest_framework.test import APITestCase

from web import models as m


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class EquipmentPhotoTests(APITestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        settings = override_settings(MEDIA_ROOT=media.name)
        settings.enable()
        self.addCleanup(settings.disable)
        region = m.Region.objects.get(name="Riyadh")
        equipment_type = m.EquipmentType.objects.create(name="Photo test")
        self.owner, self.equipment = self.create_equipment("photo-owner", region, equipment_type)
        self.other, self.other_equipment = self.create_equipment("photo-other", region, equipment_type)
        self.client.force_authenticate(self.owner)
        self.url = f"/api/v1/customer/files/equipment-photo/{self.equipment.pk}/"

    def create_equipment(self, name, region, equipment_type):
        user = m.User.objects.create_user(
            f"{name}@example.com", "Example-test-462!", is_active=True, account_status="active"
        )
        company = m.CustomerCompany.objects.create(
            account_holder=user, region=region, name=name, contact_name=name, contact_email=user.email
        )
        site = m.CustomerSite.objects.create(company=company, region=region, name=name)
        equipment = m.Equipment.objects.create(company=company, current_site=site, equipment_type=equipment_type)
        return user, equipment

    def upload(self, fmt, name, mime):
        image = BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, fmt)
        content = image.getvalue()
        self.equipment.photo.save(name, SimpleUploadedFile(name, content, mime))
        return content

    def test_customer_photo_reference_and_private_response(self):
        rows = self.client.get("/api/v1/customer/equipment/").data["equipment"]
        self.assertIsNone(rows[0]["photo_url"])
        for fmt, name, mime in (
            ("PNG", "photo.png", "image/png"),
            ("JPEG", "photo.jpg", "image/jpeg"),
            ("WEBP", "photo.webp", "image/webp"),
            ("GIF", "photo.gif", "image/gif"),
        ):
            with self.subTest(fmt=fmt):
                content = self.upload(fmt, name, mime)
                rows = self.client.get("/api/v1/customer/equipment/").data["equipment"]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["photo_url"], self.url)
                self.assertNotIn(self.equipment.photo.name, str(rows))
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], mime)
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertEqual(b"".join(response.streaming_content), content)
                self.assertTrue(response.closed)

    def test_other_company_in_same_region_cannot_read_photo(self):
        self.upload("PNG", "private.png", "image/png")
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(self.url).status_code, (401, 403))

    def test_missing_file_and_unsupported_content(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.equipment.photo.save("not-photo.svg", SimpleUploadedFile("not-photo.svg", b"<svg/>"))
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.equipment.photo.storage.delete(self.equipment.photo.name)
        self.assertEqual(self.client.get(self.url).status_code, 404)
