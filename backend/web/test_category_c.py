from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from . import models as m, test_portal as fixtures


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DraftTests(APITestCase):
    setUp = fixtures.PortalTests.setUp
    company = fixtures.PortalTests.company
    job = fixtures.PortalTests.job
    machine_and_technician = fixtures.PortalTests.machine_and_technician
    report = fixtures.PortalTests.report

    def test_requests(self):
        machine, _ = self.machine_and_technician()
        url = fixtures.C + "service-requests/"
        data = dict(site_id=self.site.pk, equipment_ids=[self.e.pk], description="Different problem")
        self.assertEqual(self.client.get(url).data["active_requests"][0]["id"], machine.pk)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 409)
        data["reviewed_requests"] = [machine.pk]
        self.assertEqual(self.client.post(url, data, format="multipart").status_code, 201)
        self.assertEqual(self.client.post(url, data, format="multipart").status_code, 409)
        machine.job.__class__.objects.filter(company=self.co).update(job_type="amc")
        self.assertEqual(self.client.get(url).data["active_requests"], [])

    def documents(self):
        report = self.report()
        report.status = "approved"
        report.save()
        self.finding = report.findings.create(component="Hose", condition="worn", proposed_action="replace")
        self.quote = m.Quotation.objects.create(job_equipment=report.job_equipment,
            inspection_report=report, region=self.r, currency="SAR")
        self.browser = Client()
        self.browser.force_login(self.staff)
        return report

    def test_quotation(self):
        self.documents()
        url = reverse("admin:web_quotationline_add")
        data = dict(quotation=self.quote.pk, finding=self.finding.pk, category="part",
                    description="New hose", quantity=1, unit_price=300, internal_unit_cost=20)
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        self.assertContains(self.browser.post(url, dict(data, description="NewHOSE",
                            separate_item="on", unit_price=555)), "Duplicate entry")
        self.assertContains(self.browser.post(url, dict(data, description="Clamp")), "separate item")
        self.assertEqual(self.browser.post(url, dict(data, description="Clamp",
                         separate_item="on")).status_code, 302)
        self.assertEqual(self.browser.post(url, dict(data, category="labor")).status_code, 302)

    def ready(self):
        r = self.documents()
        self.quote.status = "approved"
        self.quote.sent_at = self.quote.decided_at = timezone.now()
        self.quote.expires_at = timezone.now() + fixtures.timedelta(days=5)
        self.quote.number = "Q1"
        self.quote.save()
        self.line = self.quote.lines.create(finding=self.finding, category="part",
            description="Replacement hose", quantity=2, unit_price=333, line_total=666)
        a = m.JobAssignment.objects.create(job_equipment=r.job_equipment, technician=r.technician,
            assigned_by=self.staff, purpose="repair", status="accepted", responded_at=timezone.now())
        self.card = m.JobCompletionCard.objects.create(job_equipment=r.job_equipment,
            assignment=a, technician=r.technician, completed_at=timezone.now())
        self.manage = reverse("admin:web_completion_work", args=[self.card.pk])
        self.add = reverse("admin:web_completionworkitem_add")
        self.data = dict(component="Hose", work_performed="Replaced hose",
                         action_taken="Replaced", quantity_used="1")

    def test_bulk(self):
        self.ready()
        page = self.browser.get(self.manage)
        self.assertContains(page, "Replacement hose")
        self.assertNotContains(page, "333.00")
        pk = str(self.line.pk)
        data = {pk + "-" + k: v for k, v in self.data.items()}
        data.update(include=[pk], performed="on")
        self.assertEqual(self.browser.post(self.manage, data).status_code, 302)
        self.assertEqual(self.browser.post(self.manage, data).status_code, 200)
        item = self.card.work_items.get()
        self.assertEqual(item.quantity_used, 1)
        self.assertEqual(item.source_line, self.line)
        self.assertEqual(self.browser.post(self.manage, dict(remove=item.pk,
                         confirm_remove=item.pk)).status_code, 302)
        self.assertFalse(self.card.work_items.exists())
        self.assertTrue(self.quote.lines.exists())
        self.card.status = "pending_approval"
        self.card.save()
        self.assertEqual(self.browser.post(self.manage, data).status_code, 403)

    def test_dropdown(self):
        self.ready()
        page = self.browser.get(self.add, {"choice_card": self.card.pk})
        self.assertContains(page, "Replacement hose")
        data = dict(self.data, card=self.card.pk, quotation_item=self.line.pk)
        self.assertEqual(self.browser.post(self.add, data).status_code, 302)
        self.assertEqual(self.card.work_items.get().finding, self.finding)
        self.assertEqual(self.browser.post(self.add, data).status_code, 200)
        data.pop("quotation_item")
        data["finding"] = self.finding.pk
        self.assertContains(self.browser.post(self.add, data), "Duplicate entry")
        data["work_performed"] = "Pressure test"
        self.assertContains(self.browser.post(self.add, data), "separate item")
        self.assertEqual(self.browser.post(self.add, dict(data, separate_item="on")).status_code, 302)

    def test_source_finding_is_fixed_but_manual_finding_can_change(self):
        self.ready()
        other = self.finding.report.findings.create(
            component="Steering", condition="worn", proposed_action="replace")
        data = dict(self.data, card=self.card.pk, quotation_item=self.line.pk, finding=other.pk)
        self.assertEqual(self.browser.post(self.add, data).status_code, 302)
        imported = self.card.work_items.get()
        self.assertEqual(imported.finding_id, self.finding.pk)
        self.assertEqual(imported.source_line_id, self.line.pk)

        url = reverse("admin:web_completionworkitem_change", args=[imported.pk])
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        imported.refresh_from_db()
        self.assertEqual(imported.finding_id, self.finding.pk)

        data.pop("quotation_item")
        data.update(component="Steering", work_performed="Checked steering")
        self.assertEqual(self.browser.post(self.add, data).status_code, 302)
        manual = self.card.work_items.get(source_line__isnull=True)
        self.assertEqual(manual.finding_id, other.pk)
        url = reverse("admin:web_completionworkitem_change", args=[manual.pk])
        data.update(finding=self.finding.pk, separate_item="on")
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        manual.refresh_from_db()
        self.assertEqual(manual.finding_id, self.finding.pk)
        self.assertIsNone(manual.source_line_id)

    def test_other_inspector(self):
        self.ready()
        call_command("configure_portal_roles", stdout=fixtures.StringIO())
        user = m.User.objects.create_user("tech@example.com", is_active=True, is_staff=True,
                                         account_status="active")
        user.groups.add(fixtures.Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(region=self.r, user=user, employee_id="T-02")
        self.card.assignment.technician = tech
        self.card.assignment.save()
        self.card.technician = tech
        self.card.save()
        self.assertEqual(self.browser.get(self.manage).status_code, 403)
        self.browser.force_login(user)
        self.assertContains(self.browser.get(self.manage), "Replacement hose")
        data = dict(self.data, card=self.card.pk, quotation_item=self.line.pk)
        result = self.browser.post(self.add, data)
        self.assertEqual(result.status_code, 302, result.context and result.context["adminform"].form.errors)
        item = self.card.work_items.get()
        url = reverse("admin:web_completionworkitem_change", args=[item.pk])
        self.assertEqual(self.browser.post(url, dict(self.data, card=self.card.pk,
                         quantity_used=2)).status_code, 302)
