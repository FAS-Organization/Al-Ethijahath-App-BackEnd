import re
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from html.parser import HTMLParser
from uuid import uuid4
from unittest.mock import patch

from django.core.management import call_command
from django.urls import reverse

from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from web import models as m

C = "/api/v1/customer/"
S = "/api/v1/staff/"
A = "/api/v1/auth/"


def image():
    b = BytesIO()
    Image.new("RGB", (4, 4), "white").save(b, "PNG")
    return SimpleUploadedFile("signature.png", b.getvalue(), "image/png")


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class PortalTests(APITestCase):
    def assert_admin_cell(self, response, field, text):
        # Unfold adds layout classes to the same semantic table cells.
        # Verify the column class and visible value, independent of styling.
        class Cells(HTMLParser):
            def __init__(self):
                super().__init__()
                self.current = None
                self.values = []

            def handle_starttag(self, tag, attrs):
                if tag in ("td", "th") and f"field-{field}" in dict(attrs).get("class", "").split():
                    self.current = []

            def handle_data(self, data):
                if self.current is not None:
                    self.current.append(data)

            def handle_endtag(self, tag):
                if tag in ("td", "th") and self.current is not None:
                    self.values.append(" ".join("".join(self.current).split()))
                    self.current = None

        self.assertEqual(response.status_code, 200)
        parser = Cells()
        parser.feed(response.content.decode(response.charset))
        self.assertIn(text, parser.values)

    def assert_admin_link(self, response, href, text):
        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.current = None
                self.values = []

            def handle_starttag(self, tag, attrs):
                if tag == "a" and dict(attrs).get("href") == href:
                    self.current = []

            def handle_data(self, data):
                if self.current is not None:
                    self.current.append(data)

            def handle_endtag(self, tag):
                if tag == "a" and self.current is not None:
                    self.values.append(" ".join("".join(self.current).split()))
                    self.current = None

        self.assertEqual(response.status_code, 200)
        parser = Links()
        parser.feed(response.content.decode(response.charset))
        self.assertIn(text, parser.values)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = override_settings(MEDIA_ROOT=tmp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.r = m.Region.objects.get(name="Riyadh")
        self.j = m.Region.objects.get(name="Jeddah")
        self.owner, self.co, self.site = self.company("owner", self.r)
        self.other, self.co2, self.site2 = self.company("other", self.j)
        self.staff = m.User.objects.create_superuser("staff@example.com", "Staff-test-582!")
        self.e = m.Equipment.objects.create(
            company=self.co, current_site=self.site, equipment_type=m.EquipmentType.objects.create(name="Crane")
        )
        self.client.force_authenticate(self.owner)

    def test_admin_new_choices_and_saved_references(self):
        browser = Client()
        browser.force_login(self.staff)
        machine, _ = self.machine_and_technician()
        invoice = m.Invoice.objects.create(
            job=machine.job, company=self.co, region=self.r, currency="SAR",
            due_date=timezone.localdate() + timedelta(days=7),
        )
        self.site.is_active = False
        self.site.save(update_fields=["is_active"])
        self.e.is_retired = True
        self.e.save(update_fields=["is_retired"])
        job = machine.job
        job.status = "cancelled"
        job.save(update_fields=["status"])
        active_site = m.CustomerSite.objects.create(company=self.co, region=self.r, name="New")
        active_equipment = m.Equipment.objects.create(
            company=self.co, current_site=active_site, equipment_type=self.e.equipment_type,
        )
        open_job = self.job()
        open_job.site = active_site
        open_job.save(update_fields=["site"])
        for obj, parent, child, saved, available in (
            (job, "company", "site", self.site, active_site),
            (self.e, "company", "current_site", self.site, active_site),
            (invoice, "company", "job", job, open_job),
        ):
            with self.subTest(field=child):
                prefix = "admin:web_" + obj._meta.model_name
                parent_id = getattr(obj, parent + "_id")
                page = browser.get(reverse(prefix + "_add"), {"choice_" + parent: parent_id})
                form = page.context["adminform"].form
                self.assertIn(available, form.fields[child].queryset)
                self.assertNotIn(saved, form.fields[child].queryset)
                posted = type(form)(data={parent: parent_id, child: saved.pk})
                with self.assertRaises(ValidationError):
                    posted.fields[child].clean(saved.pk)
                page = browser.get(reverse(prefix + "_change", args=[obj.pk]))
                field = page.context["adminform"].form.fields[child]
                self.assertEqual(field.clean(saved.pk), saved)

        add = reverse("admin:web_jobequipment_add")
        closed_form = browser.get(add, {"choice_job": job.pk}).context["adminform"].form
        self.assertNotIn(job, closed_form.fields["job"].queryset)
        self.assertFalse(closed_form.fields["equipment"].queryset.exists())
        open_form = browser.get(add, {"choice_job": open_job.pk}).context["adminform"].form
        self.assertIn(open_job, open_form.fields["job"].queryset)
        self.assertIn(active_equipment, open_form.fields["equipment"].queryset)
        self.assertNotIn(self.e, open_form.fields["equipment"].queryset)
        saved_form = browser.get(reverse("admin:web_jobequipment_change", args=[machine.pk])).context["adminform"].form
        self.assertEqual(saved_form.fields["job"].clean(job.pk), job)
        self.assertEqual(saved_form.fields["equipment"].clean(self.e.pk), self.e)

    def test_admin_inspection_previous_choices(self):
        first = self.report()
        machine = first.job_equipment
        other = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="B")
        second = m.InspectionReport.objects.create(
            job_equipment=machine, technician=first.technician, inspected_at=timezone.now(),
            version=2, previous_version=first,
        )
        m.InspectionReport.objects.create(
            job_equipment=other, technician=first.technician, inspected_at=timezone.now(),
        )
        browser = Client()
        browser.force_login(self.staff)
        for version, expected in ((1, []), (2, []), (3, [second]), ("bad", [])):
            page = browser.get(reverse("admin:web_inspectionreport_add"), {
                "choice_job_equipment": machine.pk, "choice_version": version,
            })
            field = page.context["adminform"].form.fields["previous_version"]
            self.assertEqual(list(field.queryset), expected)
        page = browser.get(reverse("admin:web_inspectionreport_change", args=[second.pk]))
        self.assertEqual(list(page.context["adminform"].form.fields["previous_version"].queryset), [first])

    def test_admin_display_order_suggestions_and_manual_override(self):
        report = self.report()
        report.status = "draft"
        report.save(update_fields=["status"])
        other_report = m.InspectionReport.objects.create(
            job_equipment=report.job_equipment, technician=report.technician,
            inspected_at=timezone.now(), version=2,
        )
        quote = m.Quotation.objects.create(
            job_equipment=report.job_equipment, inspection_report=report,
            region=self.r, currency="SAR",
        )
        other_quote = m.Quotation.objects.create(
            job_equipment=report.job_equipment, inspection_report=report,
            region=self.r, currency="SAR", version=2,
        )
        browser = Client()
        browser.force_login(self.staff)
        cases = (
            (m.InspectionFinding, "report", report, other_report,
             {"component": "Seal", "condition": "damaged", "proposed_action": "repair", "quantity": "1"}),
            (m.QuotationLine, "quotation", quote, other_quote,
             {"category": "part", "description": "Seal", "quantity": "1",
              "unit_price": "25", "internal_unit_cost": "10"}),
        )
        for model, parent_field, parent, other, values in cases:
            with self.subTest(model=model.__name__):
                add = reverse(f"admin:web_{model._meta.model_name}_add")
                page = browser.get(add)
                self.assertContains(page, 'data-next-display-order="1"')
                self.assertContains(page, f'data-order-parent="{parent_field}"')
                data = {**values, parent_field: parent.pk}
                rows = model.objects.filter(**{parent_field: parent})
                self.assertEqual(browser.post(add, {**data, "display_order": ""}).status_code, 302)
                self.assertEqual(rows.get().display_order, 1)
                self.assertContains(browser.get(add), 'data-next-display-order="2"')
                # Simulate a stale browser suggestion: the server allocates the current next number.
                self.assertEqual(browser.post(add, {**data, "display_order": "1",
                                                    "auto_display_order": "1"}).status_code, 302)
                self.assertEqual(list(rows.values_list("display_order", flat=True)), [1, 2])
                self.assertEqual(browser.post(add, {**data, "display_order": "9"}).status_code, 302)
                self.assertEqual(browser.post(add, {**data, "display_order": "0"}).status_code, 302)
                self.assertEqual(list(rows.values_list("display_order", flat=True)), [0, 1, 2, 9])
                self.assertEqual(browser.post(add, {**data, "display_order": "",
                                                   parent_field: other.pk}).status_code, 302)
                self.assertEqual(model.objects.get(**{parent_field: other}).display_order, 1)
                row = rows.get(display_order=9)
                edit = reverse(f"admin:web_{model._meta.model_name}_change", args=[row.pk])
                self.assertNotContains(browser.get(edit), 'data-order-parent=')
                self.assertEqual(browser.post(edit, {**data, "display_order": "5"}).status_code, 302)
                row.refresh_from_db()
                self.assertEqual(row.display_order, 5)

    def test_admin_history_empty_wording_is_shared(self):
        machine, _ = self.machine_and_technician()
        browser = Client()
        browser.force_login(self.staff)
        for obj in (machine, machine.job, self.e):
            with self.subTest(model=obj._meta.model_name):
                url = reverse(f"admin:web_{obj._meta.model_name}_history", args=[obj.pk])
                self.assertContains(browser.get(url), "No change history is available for this record.")

    def test_admin_quotation_eligible_machines_and_previous_versions(self):
        report = self.report()
        report.status = "approved"
        report.save(update_fields=["status"])
        machine = report.job_equipment
        other = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="B")
        no_report = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="C")
        other_report = m.InspectionReport.objects.create(
            job_equipment=other, technician=report.technician, inspected_at=timezone.now(),
        )
        quote = m.Quotation.objects.create(job_equipment=machine, inspection_report=report,
                                            region=self.r, currency="SAR")
        unrelated = m.Quotation.objects.create(job_equipment=other, inspection_report=other_report,
                                                region=self.r, currency="SAR")
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("admin:web_quotation_add")
        def fields(version, machine_id=machine.pk):
            return browser.get(url, {"choice_job_equipment": machine_id,
                                     "choice_version": version}).context["adminform"].form.fields
        self.assertEqual(list(fields(2)["job_equipment"].queryset), [machine])
        self.assertNotIn(no_report, fields(2)["job_equipment"].queryset)
        self.assertFalse(fields(1)["previous_version"].queryset.exists())
        self.assertEqual(list(fields(2)["previous_version"].queryset), [quote])
        with self.assertRaises(ValidationError):
            fields(2)["previous_version"].clean(unrelated.pk)
        second = m.Quotation.objects.create(
            job_equipment=machine, inspection_report=report, region=self.r,
            currency="SAR", version=2, previous_version=quote,
        )
        self.assertEqual(list(fields(3)["previous_version"].queryset), [second])
        edit = reverse("admin:web_quotation_change", args=[second.pk])
        self.assertEqual(list(browser.get(edit).context["adminform"].form.fields["previous_version"].queryset),
                         [quote])
        second.status = "approved"
        second.number = "QUOTE-APPROVED"
        second.sent_at = timezone.now()
        second.expires_at = second.sent_at + timedelta(days=7)
        second.decided_at = timezone.now()
        second.save()
        self.assertFalse(fields(3)["previous_version"].queryset.exists())
        other_report.status = "superseded"
        other_report.save(update_fields=["status"])
        self.assertEqual(set(fields(3)["job_equipment"].queryset), {machine, other})

    def test_admin_commercial_line_filters_and_order(self):
        report = self.report()
        quote = m.Quotation.objects.create(
            job_equipment=report.job_equipment, inspection_report=report,
            region=self.r, currency="SAR",
        )
        other_quote = m.Quotation.objects.create(
            job_equipment=report.job_equipment, inspection_report=report,
            region=self.r, currency="SAR", version=2,
        )
        browser = Client()
        browser.force_login(self.staff)
        for model, parent_field, parent, other in (
            (m.QuotationLine, "quotation", quote, other_quote),
            (m.InvoiceLine, "invoice", self.invoice(), self.invoice("INV-2")),
        ):
            with self.subTest(model=model.__name__):
                values = {"category": "part", "description": "Seal", "quantity": 1,
                          "unit_price": 10, "line_total": 10}
                rows = [model.objects.create(**{parent_field: p}, display_order=n, **values)
                        for p, n in ((parent, 3), (other, 1), (parent, 1))]
                url = reverse(f"admin:web_{model._meta.model_name}_changelist")
                page = browser.get(url)
                self.assertContains(page, "column-display_order")
                from web.admin_labels import staff_label
                self.assertEqual(dict(page.context["cl"].filter_specs[0].lookup_choices),
                                 {parent.pk: staff_label(parent), other.pk: staff_label(other)})
                self.assertEqual(list(page.context["cl"].result_list), [rows[2], rows[0], rows[1]])
                filtered = browser.get(url, {f"{parent_field}__id__exact": parent.pk})
                self.assertEqual(list(filtered.context["cl"].result_list), [rows[2], rows[0]])

    def test_admin_notification_and_document_filters(self):
        browser = Client()
        browser.force_login(self.staff)
        for key, read_at in (("Seen", timezone.now()), ("New", None)):
            m.Notification.objects.create(
                recipient=self.owner, event_type="assignment", title=key, message="Test",
                event_key=key, read_at=read_at,
            )
        page = browser.get(reverse("admin:web_notification_changelist"), {"read_status": "unread"})
        self.assertEqual([row.title for row in page.context["cl"].result_list], ["New"])
        for name in ("title", "recipient", "read_status", "event_type", "created_at"):
            self.assertContains(page, "field-" + name)
        doc = m.GeneratedDocument.objects.create(
            invoice=self.invoice(), document_number="TEST-1", status="ready",
            template=m.DocumentTemplate.objects.get(document_type="invoice", is_active=True),
            generated_at=timezone.now(), visibility="customer",
        )
        url = reverse("admin:web_generateddocument_changelist")
        for lookup, value in (("template__document_type__exact", "inspection"),
                              ("visibility__exact", "internal"), ("status__exact", "failed"),
                              ("generated_at__isnull", "True")):
            self.assertFalse(list(browser.get(url, {lookup: value}).context["cl"].result_list))
        self.assertEqual(list(browser.get(url).context["cl"].result_list), [doc])

    def test_document_template_admin_requires_a_json_object(self):
        browser = Client()
        browser.force_login(self.staff)
        template = m.DocumentTemplate.objects.get(document_type="quotation", is_active=True)
        change_url = reverse("admin:web_documenttemplate_change", args=[template.pk])
        original_content = template.fixed_content
        fields = {
            "document_type": template.document_type,
            "version": template.version,
            "template_key": template.template_key,
            "is_active": "on",
        }

        for value in ('[]', '"Footer text"', '42', 'false', 'null'):
            with self.subTest(invalid_content=value):
                response = browser.post(change_url, {**fields, "fixed_content": value})
                self.assertFormError(
                    response.context["adminform"].form, "fixed_content",
                    "Fixed content must be a JSON object, such as {}.",
                )
                template.refresh_from_db()
                self.assertEqual(template.fixed_content, original_content)

        response = browser.post(change_url, {
            **fields, "fixed_content": '{"header": "Al Ethijahath", "footer": ["Legacy note"]}',
        })
        self.assertEqual(response.status_code, 302)
        template.refresh_from_db()
        self.assertEqual(template.fixed_content, {"header": "Al Ethijahath", "footer": ["Legacy note"]})

        response = browser.post(change_url, {**fields, "fixed_content": ""})
        self.assertEqual(response.status_code, 302)
        template.refresh_from_db()
        self.assertEqual(template.fixed_content, {})

    def test_manager_can_create_a_catalog_type_and_select_it_for_equipment(self):
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "manager@example.com", "Manager-test-582!",
            is_staff=True, is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="M1")

        browser = Client()
        browser.force_login(manager)
        add_type = reverse("admin:web_equipmenttype_add")
        result = browser.post(add_type, {"name": "Fork Lift"})
        self.assertEqual(result.status_code, 302, result.context)
        forklift = m.EquipmentType.objects.get(name="Forklift")

        duplicate = browser.post(add_type, {"name": "forklift"})
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.context["adminform"].form.errors)
        self.assertEqual(m.EquipmentType.objects.filter(name__iexact="forklift").count(), 1)

        result = browser.post(
            reverse("admin:web_equipment_add"),
            {"company": self.co.pk, "current_site": self.site.pk, "equipment_type": forklift.pk},
        )
        self.assertEqual(result.status_code, 302, result.context)
        added = m.Equipment.objects.get(company=self.co, equipment_type=forklift)
        response = self.client.get(C + "equipment/")
        self.assertEqual(response.status_code, 200)
        portal_types = {item["id"]: item["equipment_type"] for item in response.json()["equipment"]}
        self.assertEqual(portal_types[added.pk], "Forklift")

    def test_company_dependent_admin_choices(self):
        browser = Client()
        browser.force_login(self.staff)
        retired_site = m.CustomerSite.objects.create(
            company=self.co, region=self.r, name="Old warehouse", is_active=False
        )
        add = reverse("admin:web_servicejob_add")
        page = browser.get(add, {"choice_company": self.co.pk, "choice_site": retired_site.pk})
        self.assertContains(page, 'data-depends-on="company job_type requested_date"')
        form = page.context["adminform"].form
        self.assertSetEqual(set(form.fields["site"].queryset), {self.site})
        self.assertFalse(form.fields["region"].queryset.exists())
        page = browser.get(add, {"choice_company": self.co.pk, "choice_site": self.site.pk})
        form = page.context["adminform"].form
        self.assertEqual(list(form.fields["region"].queryset), [self.r])
        edit = reverse("admin:web_equipment_change", args=[self.e.pk])
        form = browser.get(edit).context["adminform"].form
        self.assertEqual(form["current_site"].value(), self.site.pk)
        refreshed = browser.get(edit, {"choice_company": self.co2.pk})
        self.assertEqual(list(refreshed.context["adminform"].form.fields["current_site"].queryset),
                         [self.site2])
        submitted = browser.post(edit, {"company": self.co.pk, "current_site": self.site2.pk,
                                        "equipment_type": self.e.equipment_type_id})
        self.assertIn("current_site", submitted.context["adminform"].form.errors)
        self.e.refresh_from_db()
        self.assertEqual(self.e.current_site, self.site)

    def test_workflow_dropdowns_follow_selected_parents(self):
        browser = Client()
        browser.force_login(self.staff)

        def choices(model, child, **parents):
            url = reverse(f"admin:web_{model}_add")
            response = browser.get(url, {"choice_" + k: v for k, v in parents.items()})
            self.assertEqual(response.status_code, 200)
            return set(response.context["adminform"].form.fields[child].queryset)

        report = self.report()
        machine = report.job_equipment
        tech = report.technician
        tech.user.groups.add(Group.objects.get_or_create(name="Technician")[0])
        self.assertEqual(choices("customersite", "region", company=self.co.pk), {self.r})
        self.assertEqual(choices("jobequipment", "equipment", job=machine.job_id), {self.e})
        self.client.force_authenticate(self.staff)
        assignment = m.JobAssignment.objects.create(
            job_equipment=machine, technician=tech, assigned_by=self.staff, purpose="inspection"
        )
        parents = {"job_equipment": machine.pk, "technician": tech.pk}
        self.assertEqual(choices("serviceappointment", "assignment", purpose="inspection", **parents),
                         {assignment})
        self.assertEqual(choices("serviceappointment", "assignment", purpose="repair", **parents), set())
        self.signed(report)
        pdf = self.post(S + f"documents/inspection/{report.pk}/publish/", {})
        self.assertEqual(choices("emailapprovalsubmission", "signing_user", source_document=pdf["id"]),
                         {self.owner})
        self.assertEqual(choices("emailapprovalsubmission", "customer_approver", source_document=pdf["id"]),
                         set())
        self.assertEqual(choices("pendingservicecharge", "invoice_line", amount="12.00",
                                 job_equipment=machine.pk), set())
        self.assertEqual(choices("invoiceline", "quotation_line", job_equipment=machine.pk), set())

    def test_report_forms_prefill_and_filter_assignments(self):
        call_command("configure_portal_roles", stdout=StringIO())
        user = m.User.objects.create_user(
            "tech@example.com", "Test-462!word", is_staff=True, is_active=True,
            account_status="active",
        )
        user.groups.add(Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(user=user, region=self.r, employee_id="TECH")
        machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=tech
        )
        other = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=tech
        )
        browser = Client()
        for model, purpose, details in [
            (m.InspectionReport, "inspection", {"inspected_at": timezone.now(), "purpose": "internal"}),
            (m.JobCompletionCard, "repair", {"completed_at": timezone.now()}),
        ]:
            with self.subTest(model=model):
                assignment = m.JobAssignment.objects.create(
                    job_equipment=machine, technician=tech, assigned_by=self.staff, purpose=purpose
                )
                m.JobAssignment.objects.create(
                    job_equipment=other, technician=tech, assigned_by=self.staff, purpose=purpose
                )
                add = reverse(f"admin:web_{model._meta.model_name}_add")
                browser.force_login(user)
                response = browser.get(add, {"choice_job_equipment": machine.pk})
                form = response.context["adminform"].form
                self.assertEqual(form["technician"].value(), tech.pk)
                self.assertFalse(form.fields["assignment"].required)
                self.assertEqual(list(form.fields["assignment"].queryset), [assignment])
                self.assertContains(response, 'data-depends-on="job_equipment technician"')

                draft = model.objects.create(job_equipment=machine, technician=tech,
                                             assignment=assignment, **details)
                browser.force_login(self.staff)
                self.assertFalse(browser.get(add).context["adminform"].form["technician"].value())
                edit = reverse(f"admin:web_{model._meta.model_name}_change", args=[draft.pk])
                form = browser.get(edit).context["adminform"].form
                self.assertEqual(form["technician"].value(), tech.pk)
                self.assertEqual(form["assignment"].value(), assignment.pk)
                self.assertEqual(list(form.fields["assignment"].queryset), [assignment])

    def test_report_submission_requires_an_accepted_assignment_but_drafts_do_not(self):
        machine, tech = self.machine_and_technician()
        self.client.force_authenticate(tech.user)
        browser = Client()
        browser.force_login(tech.user)
        now = timezone.now()
        for kind, model, purpose, form_fields in (
            ("inspection", m.InspectionReport, "inspection", {
                "purpose": "customer", "inspected_at": f"{now.date()}T10:00:00",
            }),
            ("completion", m.JobCompletionCard, "repair", {
                "completed_at": f"{now.date()}T10:00:00",
                "work_summary": "Test repair", "final_condition": "Operational",
            }),
        ):
            with self.subTest(kind=kind):
                assignment = m.JobAssignment.objects.create(
                    job_equipment=machine, technician=tech, purpose=purpose, assigned_by=self.staff,
                )
                add_url = reverse(f"admin:web_{model._meta.model_name}_add")
                response = browser.post(add_url, {
                    **form_fields, "job_equipment": machine.pk, "technician": tech.pk,
                    "version": 1, "assignment": "",
                })
                self.assertEqual(response.status_code, 302)
                report = model.objects.get(job_equipment=machine)
                self.assertIsNone(report.assignment_id)
                submit_url = reverse("portal-workflow", args=[f"{kind}-submit", report.pk])
                api_url = S + f"reports/{kind}/{report.pk}/submit/"

                self.assertContains(browser.post(submit_url), "Select a matching accepted assignment")
                self.assertIn("assignment", self.post(api_url, {}, 400)["errors"])
                report.refresh_from_db()
                self.assertEqual(report.status, "draft")
                self.assertIsNone(report.submitted_at)
                self.assertFalse(report.pdfs.exists())

                report.assignment = assignment
                report.save(update_fields=["assignment"])
                self.post(api_url, {}, 403)
                report.refresh_from_db()
                self.assertEqual(report.status, "draft")

                assignment.status = "accepted"
                assignment.responded_at = now
                assignment.save(update_fields=["status", "responded_at"])
                self.assertEqual(browser.post(submit_url).status_code, 302)
                report.refresh_from_db()
                self.assertEqual(report.status, "pending_approval")
                self.assertTrue(report.pdfs.filter(status="ready").exists())

    def test_only_report_technician_can_finalize_internal_reinspection(self):
        call_command("configure_portal_roles", stdout=StringIO())
        technician_user = m.User.objects.create_user(
            "finalize-technician@example.com", is_staff=True, is_active=True, account_status="active",
        )
        technician_user.groups.add(Group.objects.get(name="Technician"))
        technician = m.EmployeeProfile.objects.create(
            user=technician_user, region=self.r, employee_id="FINAL-TECH",
        )
        machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=technician,
        )
        report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=technician, inspected_at=timezone.now(),
            purpose=m.InspectionReport.Purpose.INTERNAL, remarks="Leak confirmed",
        )
        customer_report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=technician, inspected_at=timezone.now(), version=2,
        )
        finding = m.InspectionFinding.objects.create(
            report=report, component="Hydraulic hose", condition="damaged", proposed_action="replace",
        )
        report_url = reverse("admin:web_inspectionreport_change", args=[report.pk])
        finalize_url = reverse("portal-workflow", args=["inspection-finalize", report.pk])
        browser = Client()

        reviewers = []
        for role in ("Manager", "Admin"):
            reviewer = m.User.objects.create_user(
                f"finalize-{role.lower()}@example.com", is_staff=True, is_active=True,
                account_status="active",
            )
            reviewer.groups.add(Group.objects.get(name=role))
            m.EmployeeProfile.objects.create(user=reviewer, region=self.r, employee_id=f"FINAL-{role}")
            reviewers.append(reviewer)
        for reviewer in (*reviewers, self.staff):
            browser.force_login(reviewer)
            self.assertNotContains(browser.get(report_url), finalize_url)
            self.assertEqual(browser.post(finalize_url).status_code, 403)

        browser.force_login(technician_user)
        self.assertContains(browser.get(report_url), finalize_url)
        customer_finalize = reverse("portal-workflow", args=["inspection-finalize", customer_report.pk])
        self.assertEqual(browser.post(customer_finalize).status_code, 403)
        self.assertRedirects(browser.post(finalize_url), report_url)
        report.refresh_from_db()
        self.assertEqual(report.status, m.DocumentStatus.DRAFT)
        self.assertIsNotNone(report.finalized_at)
        self.assertIsNone(report.submitted_at)
        self.assertFalse(report.pdfs.exists())
        self.assertFalse(report.approvals.exists())
        self.assertEqual(m.AuditEvent.objects.get(
            action="inspection.finalized", record_id=str(report.pk),
        ).actor, technician_user)
        self.assertEqual(browser.post(finalize_url).status_code, 403)

        page = browser.get(report_url)
        self.assertContains(page, "Finalized")
        self.assertNotContains(page, finalize_url)
        report_list = reverse("admin:web_inspectionreport_changelist")
        finalized = browser.get(report_list, {"status__exact": "finalized"})
        drafts = browser.get(report_list, {"status__exact": "draft"})
        self.assertEqual(list(finalized.context["cl"].result_list), [report])
        self.assertEqual(list(drafts.context["cl"].result_list), [customer_report])
        self.assertEqual(browser.post(report_url, {"remarks": "Changed"}).status_code, 403)
        finding_url = reverse("admin:web_inspectionfinding_change", args=[finding.pk])
        self.assertEqual(browser.post(finding_url, {"report": customer_report.pk}).status_code, 403)
        add_url = reverse("admin:web_inspectionfinding_add")
        response = browser.post(add_url, {
            "report": report.pk, "component": "New finding", "condition": "damaged",
            "proposed_action": "replace", "quantity": "1", "display_order": "0",
        })
        self.assertIn("report", response.context["adminform"].form.errors)

        browser.force_login(self.staff)
        for model, pk in (("inspectionreport", report.pk), ("inspectionfinding", finding.pk)):
            url = reverse(f"admin:web_{model}_delete", args=[pk])
            self.assertEqual(browser.post(url, {"post": "yes"}).status_code, 403)
        self.assertEqual(report.findings.count(), 1)
        for reviewer in reviewers:
            browser.force_login(reviewer)
            self.assertContains(browser.get(report_url), "Finalized")

    def test_staff_admin_actions_search_and_profile_notice(self):
        call_command("configure_portal_roles", stdout=StringIO())
        tech_user = m.User.objects.create_user(
            "actions-tech@example.com", "Test-462!word", is_staff=True, is_active=True,
            account_status="active",
        )
        tech_user.groups.add(Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(
            user=tech_user, region=self.r, employee_id="ACTION-TECH"
        )
        machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=tech
        )
        customer_report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=tech, inspected_at=timezone.now(),
        )
        internal_report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=tech, inspected_at=timezone.now(), version=2,
            purpose="internal",
        )
        browser = Client()
        browser.force_login(tech_user)
        report_list = reverse("admin:web_inspectionreport_changelist")
        page = browser.get(report_list, {"q": machine.reference})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["cl"].result_count, 2)
        submit = reverse("portal-workflow", args=["inspection-submit", customer_report.pk])
        self.assertContains(page, submit)
        self.assertNotContains(
            page, reverse("portal-workflow", args=["inspection-submit", internal_report.pk])
        )
        self.assertNotContains(
            page, reverse("portal-workflow", args=["inspection-tablet", customer_report.pk])
        )
        edit = browser.get(reverse("admin:web_inspectionreport_change", args=[customer_report.pk]))
        self.assertContains(edit, submit)

        m.InspectionReport.objects.filter(pk=customer_report.pk).update(status="pending_approval")
        page = browser.get(report_list)
        self.assertNotContains(page, submit)
        self.assertContains(
            page, reverse("portal-workflow", args=["inspection-tablet", customer_report.pk])
        )

        manager = m.User.objects.create_user(
            "actions-manager@example.com", "Test-462!word", is_staff=True, is_active=True,
            account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        browser.force_login(manager)
        page = browser.get(report_list)
        self.assertContains(page, "Your staff account needs an employee profile")
        self.assertEqual(page.context["cl"].result_count, 0)
        m.EmployeeProfile.objects.create(user=manager, region=self.j, employee_id="ACTION-MGR")
        page = browser.get(report_list, {"q": machine.reference})
        self.assertEqual(page.context["cl"].result_count, 0)
        self.assertNotContains(page, "Your staff account needs an employee profile")

    def test_service_updates_use_separate_columns_and_keep_detailed_record_context(self):
        machine, _ = self.machine_and_technician()
        update = m.ServiceUpdate.objects.create(
            job_equipment=machine, status=machine.status, message="Technician dispatched",
        )
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("admin:web_serviceupdate_changelist"))
        self.assert_admin_link(page, f"/admin/web/serviceupdate/{update.pk}/change/", f"#{update.pk}")
        self.assert_admin_cell(page, "update", f"#{update.pk}")
        for heading in ("Job equipment", "Status", "Company", "Job site", "Equipment", "Update time"):
            self.assertContains(page, heading)
        context = f"{self.co.name} · {self.site.name} · {self.e}"
        self.assertNotContains(page, context)
        detail = browser.get(reverse("admin:web_serviceupdate_change", args=[update.pk]))
        self.assertContains(detail, context)

    def test_equipment_and_rental_order_links_keep_context_in_columns(self):
        from web.admin_labels import staff_label

        browser = Client()
        browser.force_login(self.staff)
        order = m.RentalOrder.objects.create(company=self.co, region=self.r)
        for obj, label, fields in (
            (self.e, str(self.e), ("company_name",)),
            (order, f"RNT-{order.pk}", ("region", "company", "status", "created_at")),
        ):
            with self.subTest(model=obj._meta.model_name):
                prefix = f"admin:web_{obj._meta.model_name}"
                page = browser.get(reverse(prefix + "_changelist"))
                url = reverse(prefix + "_change", args=[obj.pk])
                self.assert_admin_link(page, f"{url}", f"{label}")
                self.assertNotContains(page, staff_label(obj))
                self.assertContains(page, self.co.name)
                for field in fields:
                    self.assertContains(page, f"field-{field}")

    def test_admin_job_and_inspection_context(self):
        from web.admin_labels import ADMIN_LABELS, staff_label

        report = self.report()
        machine = report.job_equipment
        place = f"{self.co.name} · {self.site.name}"
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("admin:web_jobequipment_add"))
        self.assertContains(page, f"Job {machine.job_id} · {place}")
        page = browser.get(reverse("admin:web_servicejob_changelist"))
        job_url = reverse("admin:web_servicejob_change", args=[machine.job_id])
        self.assert_admin_link(page, f"{job_url}", f"Job {machine.job_id}")
        self.assertNotContains(page, staff_label(machine.job))
        for field in ("company", "job_site", "job_equipment"):
            self.assertContains(page, f"field-{field}")
        page = browser.get(reverse("admin:web_inspectionreport_changelist"))
        for column, value in (
            ("inspection_reference", f"{machine.reference} · v1"),
            ("purpose", report.get_purpose_display()),
            ("inspection_status", report.get_status_display()),
            ("job_company", self.co.name),
            ("job_site", self.site.name),
            ("equipment_name", str(self.e)),
        ):
            self.assertContains(page, f'field-{column}')
            self.assertContains(page, value)
        url = reverse("admin:web_inspectionreport_change", args=[report.pk])
        self.assertContains(browser.get(url), f"{place} · {self.e}")
        # Rendering the list and choice labels must reuse the preloaded context.
        report = m.InspectionReport.objects.select_related(
            *ADMIN_LABELS[m.InspectionReport][0]
        ).get(pk=report.pk)
        with self.assertNumQueries(0):
            self.assertIn(f"{machine.reference} · Customer inspection · v1", staff_label(report))

    def test_record_labels_appear_in_admin_headings_history_and_related_fields(self):
        machine, tech = self.machine_and_technician()
        start = timezone.now() + timedelta(days=2)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        reschedule = m.RescheduleRequest.objects.create(
            appointment=visit, requested_by=self.owner, original_start=visit.scheduled_start,
            original_end=visit.scheduled_end, appointment_version=visit.schedule_version,
            proposed_date=(start + timedelta(days=1)).date(), reason="Site unavailable",
        )
        browser = Client()
        browser.force_login(self.staff)
        label = f"{machine.reference} · Maintenance ·"
        visit_routes = (
            reverse("admin:web_serviceappointment_changelist"),
            reverse("admin:web_serviceappointment_change", args=[visit.pk]),
            reverse("admin:web_serviceappointment_history", args=[visit.pk]),
            reverse("admin:web_reschedulerequest_change", args=[reschedule.pk]),
        )
        for url in visit_routes:
            with self.subTest(url=url):
                page = browser.get(url)
                self.assertContains(page, label)
                self.assertNotContains(page, f"ServiceAppointment object ({visit.pk})")
                self.assertNotContains(page, f"RescheduleRequest object ({reschedule.pk})")

        # The request list shows its short link and context in separate cells.
        page = browser.get(reverse("admin:web_reschedulerequest_changelist"))
        from web.admin_labels import staff_label
        request_url = reverse("admin:web_reschedulerequest_change", args=[reschedule.pk])
        self.assert_admin_link(page, f"{request_url}", f"#{reschedule.pk}")
        self.assertNotContains(page, staff_label(reschedule))
        for field, value in (
            ("job_equipment", machine.reference), ("company", self.co.name),
            ("job_site", self.site.name), ("equipment", str(self.e)),
            ("purpose", visit.get_purpose_display()), ("status", reschedule.get_status_display()),
        ):
            self.assertContains(page, f'field-{field}')
            self.assertContains(page, value)
        self.assertContains(page, reverse("portal-workflow", args=["visit-review", reschedule.pk]))

        machine_page = browser.get(reverse("admin:web_jobequipment_changelist"))
        machine_url = reverse("admin:web_jobequipment_change", args=[machine.pk])
        self.assert_admin_link(machine_page, f"{machine_url}", f"{machine.reference}")
        self.assertNotContains(machine_page, staff_label(machine))
        for field in ("job_company", "job_site", "equipment", "technician_assignments"):
            self.assertContains(machine_page, f'field-{field}')
        self.assertContains(machine_page, reverse("portal-workflow", args=["assign", machine.pk]))
        self.assertContains(browser.get(machine_url), staff_label(machine))

    def test_admin_tablet_selects_authorized_signer_and_current_pdf(self):
        from web.publication import publish

        report = self.report()
        company_signer = m.CustomerApprover.objects.create(
            company=self.co, name="Local signer", email="signer@example.com",
        )
        other_signer = m.CustomerApprover.objects.create(
            company=self.co2, name="Other signer", email="other-signer@example.com",
        )
        m.CustomerApprover.objects.create(
            company=self.co, name="Former signer", email="former@example.com", is_active=False,
        )
        old_pdf = publish(self.staff, "inspection", report.pk)
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("portal-workflow", args=["inspection-tablet", report.pk])
        page = browser.get(url)
        self.assertContains(page, "Technician signature still required")
        self.assertContains(page, reverse("portal-staff-file", args=["pdf", old_pdf.pk, "file"]))
        self.assertContains(page, "Local signer")
        self.assertNotContains(page, "Other signer")
        self.assertNotContains(page, "Former signer")
        rejected = browser.post(url, {"signer": other_signer.pk, "customer_signature": image()})
        self.assertTrue(rejected.context["form"].has_error("signer"))
        self.assertFalse(report.approvals.exists())

        self.client.force_authenticate(self.staff)
        self.post(S + f"reports/inspection/{report.pk}/technician-signature/",
                  {"technician_signature": image()}, 201, fmt="multipart")
        current_pdf = report.pdfs.order_by("-pk").first()
        page = browser.get(url)
        self.assertContains(page, "Technician signature recorded")
        self.assertNotContains(page, 'name="technician_signature"')
        self.assertContains(page, reverse("portal-staff-file", args=["pdf", current_pdf.pk, "file"]))
        self.assertNotContains(page, reverse("portal-staff-file", args=["pdf", old_pdf.pk, "file"]))
        response = browser.post(url, {
            "signer": company_signer.pk, "customer_signature": image(),
            "approver_id": other_signer.pk, "signer_name": "Unrelated supplied name",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(report.approvals.get(signer_role="customer").customer_approver, company_signer)

    def test_admin_operation_selectors_scope_related_records(self):
        from web.publication import publish

        browser = Client()
        browser.force_login(self.staff)
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        pdf = publish(self.staff, "quotation", quote.pk)
        sent = m.QuoteEmailRequest.objects.create(
            document=pdf, recipient=self.owner.email, sent_at=timezone.now(),
        )
        m.QuoteEmailRequest.objects.create(document=pdf, recipient=self.other.email)
        reply = reverse("portal-workflow", args=["quotation-reply", quote.pk])
        field = browser.get(reply).context["form"].fields["email_request"]
        self.assertEqual(list(field.queryset), [sent])

        invoice, other_invoice = self.invoice(), self.invoice(number="INV-2")
        voided = {
            "amount": Decimal("10"), "paid_at": timezone.now(), "method": "cash",
            "status": "void", "void_reason": "Demo", "voided_at": timezone.now(),
            "voided_by": self.staff,
        }
        correction = m.Payment.objects.create(invoice=invoice, **voided)
        m.Payment.objects.create(invoice=other_invoice, **voided)
        pay = reverse("portal-workflow", args=["invoice-pay", invoice.pk])
        field = browser.get(pay).context["form"].fields["corrects_id"]
        self.assertEqual(list(field.queryset), [correction])
        response = browser.post(pay, {
            "amount": "10.00", "method": "cash", "paid_at": timezone.now().isoformat(),
            "corrects_id": correction.pk, "idempotency_key": uuid4(),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(correction.replacement.invoice_id, invoice.pk)
        self.assertFalse(browser.get(pay).context["form"].fields["corrects_id"].queryset.exists())

        group, _ = Group.objects.get_or_create(name="Technician")
        expected = []
        for region in (self.r, self.j):
            user = m.User.objects.create_user(
                f"dispatch-{region.pk}@example.com", is_active=True, is_staff=True,
                account_status="active",
            )
            user.groups.add(group)
            profile = m.EmployeeProfile.objects.create(
                user=user, region=region, employee_id=f"DISPATCH-{region.pk}",
            )
            if region == self.r:
                expected.append(profile)
        assign = reverse("portal-workflow", args=["assign", report.job_equipment_id])
        choices = browser.get(assign).context["form"].fields["technician_id"].queryset
        self.assertEqual(list(choices), expected)

    def test_admin_payment_datetime_preserves_utc(self):
        from datetime import datetime, timezone as utc_timezone

        invoice = self.invoice()
        url = reverse("portal-workflow", args=["invoice-pay", invoice.pk])
        browser = Client()
        browser.force_login(self.staff)
        with timezone.override("Asia/Riyadh"):
            page = browser.get(url)
            self.assertContains(page, 'type="datetime-local"')
            self.assertContains(page, "Paid at (UTC)")
            response = browser.post(url, {
                "amount": "10.00", "method": "cash", "paid_at": "2026-12-04T07:00:12",
                "idempotency_key": uuid4(),
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            invoice.payments.get().paid_at,
            datetime(2026, 12, 4, 7, 0, 12, tzinfo=utc_timezone.utc),
        )

    def test_admin_calculates_draft_commercial_line_totals(self):
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        m.Quotation.objects.filter(pk=quote.pk).update(status="draft", sent_at=None, expires_at=None)
        invoice = m.Invoice.objects.create(
            company=self.co, job=report.job_equipment.job, region=self.r,
            currency=self.r.currency, due_date=timezone.localdate(),
        )
        browser = Client()
        browser.force_login(self.staff)
        for model, parent_field, parent in (
            (m.QuotationLine, "quotation", quote), (m.InvoiceLine, "invoice", invoice),
        ):
            with self.subTest(model=model):
                add = reverse(f"admin:web_{model._meta.model_name}_add")
                page = browser.get(add)
                self.assertContains(page, 'data-line-total="true"')
                self.assertTrue(page.context["adminform"].form.fields["line_total"].disabled)
                data = {
                    parent_field: parent.pk, "category": "service", "description": "Test labor",
                    "quantity": "1.005", "unit_price": "1.00", "line_total": "99.99",
                    "display_order": 0,
                }
                if model is m.QuotationLine:
                    data["internal_unit_cost"] = "0.00"
                response = browser.post(add, data)
                self.assertEqual(response.status_code, 302, getattr(response, "context", None))
                line = model.objects.get(**{parent_field: parent})
                self.assertEqual(line.line_total, Decimal("1.01"))
                edit = reverse(f"admin:web_{model._meta.model_name}_change", args=[line.pk])
                data.pop("line_total")
                response = browser.post(edit, {**data, "quantity": "1.004"})
                self.assertEqual(response.status_code, 302, getattr(response, "context", None))
                line.refresh_from_db()
                self.assertEqual(line.line_total, Decimal("1.00"))

    def test_admin_publication_links_to_the_generated_pdf_for_authorized_staff(self):
        from django.contrib.auth.models import Permission

        report = self.report()
        action = reverse("portal-workflow", args=["inspection-publish", report.pk])
        record = reverse("admin:web_inspectionreport_change", args=[report.pk])
        browser = Client()
        browser.force_login(self.staff)
        self.assert_admin_link(browser.get(action), f"{record}", f"Back to record")
        page = browser.post(action, follow=True)
        pdf = report.pdfs.get()
        pdf_url = reverse("portal-staff-file", args=["pdf", pdf.pk, "file"])
        self.assert_admin_link(page, f"{pdf_url}", f"Download PDF")
        download = browser.get(pdf_url)
        self.assertEqual(download.status_code, 200)
        self.assertTrue(b"".join(download.streaming_content).startswith(b"%PDF-"))

        publisher = m.User.objects.create_user(
            "publisher@example.com", is_active=True, is_staff=True, account_status="active",
        )
        m.EmployeeProfile.objects.create(user=publisher, region=self.r, employee_id="PUBLISHER")
        publisher.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="web",
            codename__in=("add_generateddocument", "view_inspectionreport"),
        ))
        browser.force_login(publisher)
        page = browser.post(action, follow=True)
        self.assertContains(page, "Publish PDF completed.")
        self.assertNotContains(page, pdf_url)
        self.assertEqual(browser.get(pdf_url).status_code, 403)

    @override_settings(PDF_BRANDED_LAYOUT=True)
    def test_branded_pdf_uses_linked_equipment_for_admin_created_job(self):
        from web.publication import publish, render_pdf

        self.e.brand = "Toyota"
        self.e.model_name = "8FD25"
        self.e.customer_asset_number = "FL-001"
        self.e.serial_number = "SER-123"
        self.e.save()
        report = self.report()
        machine = report.job_equipment
        self.assertEqual(machine.equipment_snapshot, {})
        with patch("web.publication.render_pdf", wraps=render_pdf) as renderer:
            pdf = publish(self.staff, "inspection", report.pk)
        self.assertEqual(
            renderer.call_args.kwargs["context"]["equipment"],
            "Crane · Toyota · 8FD25 · FL-001 · S/N: SER-123",
        )
        with pdf.file.open("rb") as fp:
            self.assertTrue(fp.read().startswith(b"%PDF-"))
        machine.refresh_from_db()
        self.assertEqual(machine.equipment_snapshot, {})
        self.e.brand = "Changed later"
        self.e.save(update_fields=["brand"])
        with patch("web.publication.render_pdf", wraps=render_pdf) as renderer:
            self.assertEqual(publish(self.staff, "inspection", report.pk).pk, pdf.pk)
            renderer.assert_not_called()

    def test_admin_operation_renders_field_and_general_errors(self):
        invoice = self.invoice()
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("portal-workflow", args=["invoice-pay", invoice.pk])
        response = browser.post(url, {
            "amount": "9999.00", "method": "cash", "paid_at": timezone.now().isoformat(),
            "idempotency_key": uuid4(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("amount"))
        self.assertFalse(invoice.payments.exists())

        report = self.report()
        m.InspectionReport.objects.filter(pk=report.pk).update(status="draft")
        publish = reverse("portal-workflow", args=["inspection-publish", report.pk])
        response = browser.post(publish)
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "This version is not available for customer publication.",
            response.context["form"].non_field_errors(),
        )

    def test_admin_job_equipment_work_and_quotation_status_columns(self):
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "status-manager@example.com", "Test-462!word", is_staff=True,
            is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="STATUS-MGR")
        technician = m.User.objects.create_user(
            "status-tech@example.com", "Test-462!word", is_staff=True,
            is_active=True, account_status="active",
        )
        technician.groups.add(Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(user=technician, region=self.r, employee_id="STATUS-TECH")
        now = timezone.now()

        def machine(status):
            return m.JobEquipment.objects.create(
                job=self.job(), equipment=self.e, suffix="A",
                assigned_technician=tech, status=status,
            )

        def quote(row, version, status, expired=False):
            report = row.inspectionreport_versions.first()
            if report is None:
                report = m.InspectionReport.objects.create(
                    job_equipment=row, technician=tech, inspected_at=now, status="approved",
                )
            values = {}
            if status != "draft":
                values.update(number=f"STATUS-{row.pk}-{version}", sent_at=now - timedelta(days=2),
                              expires_at=now + timedelta(days=-1 if expired else 2))
            if status in ("approved", "rejected"):
                values["decided_at"] = now
            return m.Quotation.objects.create(
                job_equipment=row, inspection_report=report, region=self.r, currency="SAR",
                version=version, status=status, **values,
            )

        approved = machine("scheduled")
        quote(approved, 1, "approved")
        quote(approved, 2, "draft")
        sent = machine("awaiting_approval")
        quote(sent, 1, "sent")
        quote(sent, 2, "draft")
        expired = machine("quotation")
        quote(expired, 1, "sent", expired=True)
        draft = machine("inspection")
        quote(draft, 1, "draft")
        rejected = machine("quotation")
        quote(rejected, 1, "rejected")
        new = machine("not_started")

        browser = Client()
        url = reverse("admin:web_jobequipment_changelist")
        for user in (self.staff, manager):
            browser.force_login(user)
            page = browser.get(url)
            self.assertContains(page, "column-work_status")
            self.assertContains(page, "column-quotation_status")
            self.assert_admin_cell(page, "work_status", "Scheduled")
            self.assert_admin_cell(page, "quotation_status", "Approved")
            cl = page.context["cl"]
            self.assertEqual({row.pk: cl.model_admin.quotation_status(row) for row in cl.result_list}, {
                approved.pk: "Approved", sent.pk: "Sent", expired.pk: "Expired",
                draft.pk: "Draft", rejected.pk: "Rejected", new.pk: "Not created",
            })
            self.assertEqual(browser.get(url, {"status__exact": "scheduled"}).context["cl"].result_list[0].pk,
                             approved.pk)
        browser.force_login(technician)
        page = browser.get(url)
        self.assertContains(page, "column-work_status")
        self.assertNotContains(page, "column-quotation_status")

    def test_assignment_list_shows_completed_equipment_and_accepted_assignment(self):
        machine, tech = self.machine_and_technician()
        machine.status = m.JobEquipment.Status.COMPLETED
        machine.completed_at = timezone.now()
        machine.save(update_fields=["status", "completed_at"])
        assignment = m.JobAssignment.objects.create(
            job_equipment=machine, technician=tech, assigned_by=self.staff,
            purpose=m.JobAssignment.Purpose.REPAIR, status=m.JobAssignment.Status.ACCEPTED,
            responded_at=timezone.now(),
        )
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("admin:web_jobassignment_changelist"))
        url = reverse("admin:web_jobassignment_change", args=[assignment.pk])
        self.assert_admin_link(page, f"{url}", f"#{assignment.pk}")
        for field in ("job_equipment", "company", "job_site", "equipment", "technician", "purpose"):
            self.assertContains(page, f'field-{field}')
        for value in (machine.reference, self.co.name, self.site.name, str(self.e), str(tech)):
            self.assertContains(page, value)
        self.assertContains(page, "Work status")
        self.assertContains(page, "Assignment status")
        self.assert_admin_cell(page, "work_status", "Completed")
        self.assert_admin_cell(page, "assignment_status", "Accepted")
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, m.JobAssignment.Status.ACCEPTED)

    def company(self, name, r):
        u = m.User.objects.create_user(
            name + "@example.com", "Test-462!word", is_active=True, account_status="active"
        )
        c = m.CustomerCompany.objects.create(
            account_holder=u, region=r, name=name, contact_name=name, contact_email=u.email
        )
        return (
            u,
            c,
            m.CustomerSite.objects.create(company=c, region=r, name=name, address="Warehouse"),
        )

    def post(self, path, data, status=200, fmt="json"):
        res = self.client.post(path, data, format=fmt)
        self.assertEqual(res.status_code, status, getattr(res, "data", ""))
        return res.data

    def job(self):
        return m.ServiceJob.objects.create(
            company=self.co,
            site=self.site,
            region=self.r,
            job_type="service",
            description="Repair forklift",
        )

    def invoice(self, number="INV-1"):
        job = self.job()
        now = timezone.now()
        return m.Invoice.objects.create(
            company=self.co,
            region=self.r,
            job=job,
            status="issued",
            issued_at=now,
            number=number,
            currency="SAR",
            due_date=now.date(),
            issue_date=now.date(),
            subtotal=Decimal("100.00"),
            total=Decimal("100.00"),
        )

    def draft_invoice_with_pending_charges(self):
        job = self.job()
        machine = m.JobEquipment.objects.create(
            job=job, equipment=self.e, suffix="A", status="completed",
        )
        invoice = m.Invoice.objects.create(
            job=job, company=self.co, region=self.r, currency="SAR",
            due_date=timezone.localdate() + timedelta(days=7),
        )
        charges = [
            m.PendingServiceCharge.objects.create(
                job_equipment=machine, amount=Decimal("500.00"), description=description,
                published_at=timezone.now(),
            )
            for description in ("Brake repair", "Hydraulic repair")
        ]
        return invoice, charges

    def test_invoice_issue_clears_only_the_selected_pending_charge(self):
        invoice, (brakes, hydraulics) = self.draft_invoice_with_pending_charges()
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "charge-manager@example.com", is_staff=True, is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="BILL-1")
        browser = Client()
        browser.force_login(manager)
        add = reverse("portal-workflow", args=["invoice-add-charges", invoice.pk])
        self.assertContains(browser.get(add), "Brake repair")
        self.assertContains(browser.get(add), "Hydraulic repair")
        self.assertEqual(browser.post(add, {"charges": [brakes.pk]}).status_code, 302)
        brakes.refresh_from_db()
        self.assertEqual(brakes.invoice_line.invoice_id, invoice.pk)
        self.assertEqual(brakes.invoice_line.line_total, Decimal("500.00"))
        self.assertEqual(brakes.invoice_line.description, "Brake repair")
        self.assertNotContains(browser.get(add), "Brake repair")
        self.assertEqual(browser.post(add, {"charges": [brakes.pk]}).status_code, 200)
        self.assertEqual(invoice.lines.count(), 1)

        def pending_ids():
            response = self.client.get(C + "billing/")
            self.assertEqual(response.status_code, 200)
            return {row["id"] for row in response.data["pendingServiceCharges"]}

        self.assertEqual(pending_ids(), {brakes.pk, hydraulics.pk})
        issue = reverse("portal-workflow", args=["invoice-issue", invoice.pk])
        self.assertEqual(browser.post(issue, {}).status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "issued")
        self.assertEqual(invoice.balance_due, Decimal("500.00"))
        self.assertEqual(pending_ids(), {hydraulics.pk})

    def test_removing_draft_lines_and_discarding_draft_releases_charges(self):
        invoice, (brakes, hydraulics) = self.draft_invoice_with_pending_charges()
        browser = Client()
        browser.force_login(self.staff)
        add = reverse("portal-workflow", args=["invoice-add-charges", invoice.pk])
        self.assertEqual(browser.post(add, {"charges": [brakes.pk, hydraulics.pk]}).status_code, 302)
        self.assertEqual(invoice.lines.count(), 2)
        from web.staff_forms import task_available
        self.assertFalse(task_available(self.staff, "invoice-add-charges", invoice))
        empty = browser.get(add)
        self.assertContains(empty, "No pending charges available to add.")
        self.assertNotContains(empty, 'type="submit" class="default"')
        self.assertContains(browser.post(add, {"charges": [brakes.pk]}),
                            "No pending charges available to add.")
        self.assertEqual(invoice.lines.count(), 2)
        brakes.refresh_from_db()
        line_id = brakes.invoice_line_id
        remove = reverse("portal-workflow", args=["invoice-remove-charges", invoice.pk])
        self.assertEqual(browser.post(remove, {"lines": [line_id]}).status_code, 302)
        brakes.refresh_from_db()
        self.assertIsNone(brakes.invoice_line_id)
        self.assertFalse(m.InvoiceLine.objects.filter(pk=line_id).exists())
        self.assertEqual(invoice.lines.count(), 1)
        self.assertTrue(task_available(self.staff, "invoice-add-charges", invoice))
        self.assertContains(browser.get(add), "Brake repair")

        discard = reverse("portal-workflow", args=["invoice-discard", invoice.pk])
        self.assertEqual(browser.post(discard, {"confirm": "on"}).status_code, 302)
        hydraulics.refresh_from_db()
        self.assertIsNone(hydraulics.invoice_line_id)
        self.assertFalse(m.Invoice.objects.filter(pk=invoice.pk).exists())

    def test_admin_invoice_payment_balances_and_filters(self):
        now = timezone.now()
        from zoneinfo import ZoneInfo
        today = timezone.localdate(now, timezone=ZoneInfo(self.r.timezone))

        def invoice(number, status="issued", total="100", overdue=False):
            date = today - timedelta(days=2)
            return m.Invoice.objects.create(
                company=self.co, region=self.r, job=self.job(), currency="SAR", number=number,
                status=status, issued_at=now if status == "issued" else None,
                issue_date=date, due_date=today - timedelta(days=1) if overdue else today,
                subtotal=Decimal(total), total=Decimal(total),
            )

        def payment(row, amount):
            return m.Payment.objects.create(
                invoice=row, amount=Decimal(amount), paid_at=now, method="cash",
            )

        def credit(row, amount, suffix):
            return m.CreditNote.objects.create(
                invoice=row, amount=Decimal(amount), number=f"CN-{row.pk}-{suffix}",
                reason="Adjustment", created_by=self.staff,
            )

        unpaid = invoice("UNPAID", overdue=True)
        partial = invoice("PARTIAL", overdue=True)
        payment(partial, "10")
        payment(partial, "20")
        credit(partial, "5", 1)
        credit(partial, "10", 2)
        void_payment = payment(partial, "15")
        void_payment.status = "void"
        void_payment.voided_at = now
        void_payment.voided_by = self.staff
        void_payment.void_reason = "Correction"
        void_payment.save()

        paid = invoice("PAID", total="0.30", overdue=True)
        payment(paid, "0.10")
        payment(paid, "0.20")
        credited = invoice("CREDITED", overdue=True)
        credit(credited, "100", 1)
        future = invoice("FUTURE")
        payment(future, "25")
        draft = invoice("DRAFT", status="draft", overdue=True)
        void = invoice("VOID", status="void", overdue=True)

        browser = Client()
        browser.force_login(self.staff)
        url = reverse("admin:web_invoice_changelist")
        page = browser.get(url)
        for name in ("payment_status", "paid_amount", "credited_amount", "pending_amount"):
            self.assertContains(page, f"column-{name}")
        cl = page.context["cl"]
        rows = {row.pk: row for row in cl.result_list}
        self.assertEqual(set(rows), {unpaid.pk, partial.pk, paid.pk, credited.pk, future.pk, draft.pk, void.pk})
        for row in rows.values():
            self.assertEqual(row._ledger_paid, row.amount_paid)
            self.assertEqual(row._ledger_credited, row.amount_credited)
            self.assertEqual(row._ledger_balance, row.balance_due)
            self.assertEqual(row._ledger_payment_status, row.payment_status)
            self.assertEqual(row._ledger_overdue, row.is_overdue)
        self.assertEqual(cl.model_admin.pending_amount(rows[draft.pk]), None)
        self.assertEqual(cl.model_admin.pending_amount(rows[void.pk]), "0.00")
        self.assertEqual(cl.model_admin.paid_amount(rows[partial.pk]), "30.00")
        self.assertEqual(cl.model_admin.credited_amount(rows[partial.pk]), "15.00")
        self.assertEqual(cl.model_admin.pending_amount(rows[partial.pk]), "55.00")
        self.assert_admin_cell(page, "payment_status", "Partially paid")
        for lookup, expected in (
            ({"payment_status": "unpaid"}, [unpaid]),
            ({"payment_status": "partially_paid"}, [partial, future]),
            ({"payment_status": "paid"}, [paid, credited]),
            ({"payment_status": "not_payable"}, [draft, void]),
            ({"overdue": "yes"}, [unpaid, partial]),
            ({"overdue": "no"}, [paid, credited, future, draft, void]),
            ({"overdue": "yes", "payment_status": "partially_paid"}, [partial]),
        ):
            result = browser.get(url, lookup).context["cl"].result_list
            self.assertEqual({row.pk for row in result}, {row.pk for row in expected})
        payments = browser.get(reverse("admin:web_payment_changelist")).context["cl"].result_list
        self.assertEqual({row.pk for row in payments}, set(m.Payment.objects.values_list("pk", flat=True)))
        self.assertIn(void_payment.pk, {row.pk for row in payments})

    def test_admin_invoice_overdue_uses_local_date_and_region_scope(self):
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "invoice-manager@example.com", "Test-462!word", is_staff=True,
            is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="INV-MGR")
        m.Region.objects.filter(pk=self.j.pk).update(timezone="Asia/Dubai")
        now = timezone.now().replace(hour=20, minute=30, second=0, microsecond=0)
        # Same UTC due date: Riyadh is still on that date, Dubai is already tomorrow.
        def invoice(job, number):
            return m.Invoice.objects.create(
                job=job, company=job.company, region=job.region, currency=job.region.currency,
                number=number, status="issued", issued_at=now - timedelta(days=1),
                issue_date=now.date() - timedelta(days=1), due_date=now.date(),
                subtotal=Decimal("100"), total=Decimal("100"),
            )
        regional = invoice(self.job(), "LOCAL")
        other = invoice(m.ServiceJob.objects.create(
            company=self.co2, site=self.site2, region=self.j, job_type="service",
            description="Other region",
        ), "OTHER")
        browser = Client()
        url = reverse("admin:web_invoice_changelist")
        browser.force_login(self.staff)
        with patch("web.portal_admin.timezone.now", return_value=now):
            self.assertEqual(list(browser.get(url, {"overdue": "yes"}).context["cl"].result_list), [other])
            self.assertEqual(list(browser.get(url, {"overdue": "no"}).context["cl"].result_list), [regional])
            browser.force_login(manager)
            self.assertEqual(list(browser.get(url, {"payment_status": "unpaid"}).context["cl"].result_list),
                             [regional])
            self.assertFalse(list(browser.get(url, {"overdue": "yes"}).context["cl"].result_list))

    def test_credits_separate_from_payments_and_preserve_invoice(self):
        invoice = self.invoice()
        m.Payment.objects.create(
            invoice=invoice, amount=Decimal("20"), method="cash", paid_at=timezone.now()
        )
        path = S + f"invoices/{invoice.pk}/credit-notes/"
        data = {"amount": "30.00", "reason": "Corrected labour charge", "number": "CN-1"}
        self.post(path, data, 403)
        self.client.force_authenticate(self.staff)
        note = self.post(path, data, 201)
        self.assertEqual(self.post(path, data)["id"], note["id"])
        self.post(path, {**data, "amount": "51", "number": "CN-2"}, 400)
        self.client.force_authenticate(self.owner)
        row = self.client.get(C + "billing/ledger/").data["invoices"][0]
        self.assertEqual(
            (row["total"], row["amount_paid"], row["amount_credited"], row["balance_due"]),
            ("100.00", "20.00", "30.00", "50.00"),
        )
        with self.assertRaises(ValidationError):
            m.Payment.objects.create(
                invoice=invoice, amount=Decimal("51"), method="cash", paid_at=timezone.now()
            )
        self.client.force_authenticate(self.staff)
        self.post(path, {**data, "amount": "50", "number": "CN-2"}, 201)
        self.post(path, {**data, "amount": "1", "number": "CN-3"}, 400)
        self.assertEqual(invoice.payment_status, "paid")
        self.assertEqual(invoice.total, Decimal("100"))
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(C + "billing/ledger/").data["invoices"], [])

    def inbox_fixture(self):
        call_command("configure_portal_roles", stdout=StringIO())
        def employee(name, role, region):
            user = m.User.objects.create_user(
                name + "@example.com", is_staff=True, is_active=True, account_status="active",
            )
            user.groups.add(Group.objects.get(name=role))
            return m.EmployeeProfile.objects.create(user=user, employee_id=name, region=region)

        self.t1 = employee("first", "Technician", self.r)
        self.t2 = employee("second", "Technician", self.r)
        self.manager = employee("dispatcher", "Manager", self.r)
        self.peer = employee("peer", "Manager", self.r)
        self.remote = employee("remote", "Manager", self.j)
        self.sales = employee("sales", "Sales Executive", self.r)
        machine = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="A")
        self.assignment = m.JobAssignment.objects.create(
            job_equipment=machine, purpose="inspection", assigned_by=self.manager.user,
            technician=self.t1,
        )
        self.inbox = reverse("staff-inbox")
        self.preview = reverse("staff-inbox-preview")
        self.browser = Client()
        self.browser.force_login(self.t1.user)

    def staff_recipients(self, event, *profiles):
        rows = m.Notification.objects.filter(event_key__startswith="staff:v2:", event_type=event)
        self.assertCountEqual(rows.values_list("recipient_id", flat=True),
                              [p.user_id for p in profiles])
        self.assertFalse(m.NotificationDelivery.objects.filter(notification__in=rows).exists())
        return rows

    def test_staff_events_private_dispatch_and_reassignment(self):
        self.inbox_fixture()
        machine = self.assignment.job_equipment
        url = S + f"services/{machine.pk}/assign/"
        data = {"technician_id": self.t2.pk, "purpose": "repair"}
        self.client.force_authenticate(self.manager.user)
        assigned = self.post(url, data, 201)
        self.post(url, data)
        self.staff_recipients("assignment", self.t2)
        self.client.force_authenticate(self.t2.user)
        self.post(S + f"assignments/{assigned['id']}/respond/", {"status": "accepted"})
        self.staff_recipients("assignment_response", self.manager)
        self.client.force_authenticate(self.peer.user)
        other = self.post(url, {**data, "technician_id": self.t1.pk, "reason": "Shift change"}, 201)
        self.staff_recipients("reassigned", self.t2)
        self.staff_recipients("assignment", self.t2, self.t1)
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{other['id']}/respond/",
                  {"status": "declined", "reason": "Already booked"})
        replies = self.staff_recipients("assignment_response", self.manager, self.peer)
        self.assertIn("Already booked", replies.get(recipient=self.peer.user).message)
        self.assertContains(self.browser.get(self.preview), "assigned")
        self.assertNotContains(self.browser.get(self.preview), "Already booked")

    def test_staff_events_registration_region_and_open(self):
        self.inbox_fixture()
        self.client.force_authenticate(None)
        data = {"fullName": "Portal Customer", "companyName": "New workshop",
                "phone": "0500000000", "regionId": self.r.pk, "email": "new@example.com",
                "password": "Something!2026-542"}
        self.post(A + "register/", data, 201)
        self.post(A + "register/", data, 201)
        rows = self.staff_recipients("customer_registered", self.manager, self.peer, self.sales)
        note = rows.get(recipient=self.manager.user)
        post = {"action": "open", "note": note.pk}
        self.assertEqual(self.browser.post(self.inbox, post).status_code, 404)
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.preview), "New workshop")
        company = m.CustomerCompany.objects.get(name="New workshop")
        self.assertRedirects(self.browser.post(self.inbox, post),
                             reverse("admin:web_customercompany_change", args=[company.pk]))
        self.manager.region = self.j
        self.manager.save()
        self.assertNotContains(self.browser.get(self.inbox), "New workshop")
        self.assertEqual(self.browser.post(self.inbox, post).status_code, 404)

    def test_staff_events_service_rental_and_inactive(self):
        self.inbox_fixture()
        self.peer.user.is_active = False
        self.peer.user.save()
        self.remote.region = self.r
        self.remote.save()
        self.remote.user.groups.set([Group.objects.get(name="Admin")])
        self.post(C + "service-requests/", {"site_id": self.site.pk, "equipment_ids": [self.e.pk],
                                           "reviewed_requests": [self.assignment.job_equipment_id],
                                           "description": "Repair my forklift"}, 201)
        self.staff_recipients("service_requested", self.manager, self.remote)
        m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=2)
        self.post(C + "rentals/", {"items": [{"id": "drill", "quantity": 1}]}, 201)
        self.staff_recipients("rental_requested", self.manager, self.remote)
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.preview), "New rental order")
        self.assertContains(self.browser.get(self.inbox), "New service request")

        self.manager.user.groups.set([Group.objects.get(name="Sales Executive")])
        self.assertNotContains(self.browser.get(self.inbox), "New service request")

    def test_staff_events_appointment_and_request(self):
        self.inbox_fixture()
        self.browser.force_login(self.manager.user)
        start = (timezone.now() + timedelta(days=6)).replace(hour=10, minute=0, second=0, microsecond=0)
        data = {"job_equipment": self.assignment.job_equipment_id, "technician": self.t1.pk,
                "assignment": self.assignment.pk, "purpose": "inspection", "status": "planned",
                "scheduled_start": f"{start.date()}T10:00:00", "scheduled_end": f"{start.date()}T11:00:00",
                "schedule_version": 1}
        response = self.browser.post(reverse("admin:web_serviceappointment_add"), data)
        self.assertEqual(response.status_code, 302)
        visit = self.staff_recipients("appointment_scheduled", self.t1).get().appointment
        request = self.post(C + f"appointments/{visit.pk}/reschedule/",
                            {"date": str((start + timedelta(days=2)).date()), "reason": "Closed"}, 201)
        self.staff_recipients("visit_request", self.manager, self.peer)
        self.post(C + f"reschedules/{request['id']}/respond/", {"action": "withdraw"})
        self.staff_recipients("visit_request", self.manager, self.peer, self.manager, self.peer)
        url = reverse("admin:web_serviceappointment_change", args=[visit.pk])
        self.assertEqual(self.browser.post(url, {**data, "status": "cancelled"}).status_code, 302)
        self.staff_recipients("visit_changed", self.t1)

    def test_staff_events_progress_and_billing_exclude_actor(self):
        from web.staff_events import workflow_event

        self.inbox_fixture()
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{self.assignment.pk}/respond/", {"status": "accepted"})
        machine = self.assignment.job_equipment
        self.post(S + f"services/{machine.pk}/progress/",
                  {"status": "awaiting_parts", "visibility": "internal", "message": "Private cost"}, 201)
        rows = self.staff_recipients("service_progress", self.manager, self.peer)
        self.assertFalse(rows.filter(message__contains="Private cost").exists())
        invoice = self.invoice()
        workflow_event(self.manager.user, "invoice.issued", invoice)
        workflow_event(self.manager.user, "invoice.issued", invoice)
        self.staff_recipients("invoice_issued", self.peer)
        self.client.force_authenticate(self.manager.user)
        pay = {"idempotency_key": str(uuid4()), "amount": "24.00", "method": "cash",
               "paid_at": timezone.now().isoformat()}
        self.post(S + f"invoices/{invoice.pk}/payments/", pay, 201)
        self.post(S + f"invoices/{invoice.pk}/payments/", pay)
        self.staff_recipients("payment_recorded", self.peer)
        self.post(S + f"invoices/{invoice.pk}/credit-notes/",
                  {"number": "CN-30", "reason": "Adjustment", "amount": "30"}, 201)
        self.staff_recipients("credit_issued", self.peer)

    def test_staff_events_reports_and_quotation(self):
        from web.staff_events import workflow_event

        self.inbox_fixture()
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{self.assignment.pk}/respond/", {"status": "accepted"})
        machine = self.assignment.job_equipment
        report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=self.t1, inspected_at=timezone.now(),
            assignment=self.assignment,
        )
        self.post(S + f"reports/inspection/{report.pk}/submit/", {})
        self.staff_recipients("report_approval", self.manager, self.peer)
        workflow_event(self.owner, "inspection.approved", report)
        recipients = self.staff_recipients("report_approved", self.manager, self.peer,
                                           self.sales, self.t1)
        note = recipients.get(recipient=self.t1.user)
        self.assertRedirects(self.browser.post(self.inbox, {"action": "open", "note": note.pk}),
                             reverse("admin:web_inspectionreport_change", args=[report.pk]))
        quote = m.Quotation.objects.create(job_equipment=machine, inspection_report=report,
                                           region=self.r, currency="SAR")
        workflow_event(self.sales.user, "quotation.approved", quote)
        self.staff_recipients("quotation_decision", self.manager, self.peer)
        self.browser.force_login(self.staff)
        self.assertNotContains(self.browser.get(self.inbox), note.title)
        self.assertContains(self.browser.get(reverse("admin:web_notification_changelist")),
                            note.title)

    def test_staff_events_stale_visit_and_registration_fallback(self):
        from web.staff_events import visit_changed, workflow_event

        self.inbox_fixture()
        visit = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            technician=self.t1, assignment=self.assignment,
            scheduled_start=timezone.now() + timedelta(days=2),
            scheduled_end=timezone.now() + timedelta(days=2, hours=1),
        )
        self.client.force_authenticate(self.manager.user)
        self.post(S + f"services/{self.assignment.job_equipment_id}/assign/",
                  {"technician_id": self.t2.pk, "purpose": "inspection", "reason": "Changed"}, 201)
        visit_changed(self.manager.user, visit)
        self.staff_recipients("visit_changed")
        self.remote.user.groups.clear()
        workflow_event(self.other, "customer.registered", self.co2)
        only = m.Notification.objects.get(event_type="customer_registered")
        self.assertEqual(only.recipient, self.staff)
        self.browser.force_login(self.staff)
        self.assertContains(self.browser.get(self.preview), only.title)

    def test_staff_shortcut_response_and_stale_click(self):
        self.inbox_fixture()
        note = self.staff_note(self.t1.user, "Pending dispatch")
        for url in (self.inbox, self.preview):
            self.assertContains(self.browser.get(url), "Respond to assignment")
        post = {"note": note.pk, "action": "workflow"}
        url = reverse("portal-workflow", args=["assignment-respond", self.assignment.pk])
        self.browser.force_login(self.t2.user)
        self.assertEqual(self.browser.post(self.inbox, post).status_code, 404)
        self.browser.force_login(self.t1.user)
        self.assertRedirects(self.browser.post(self.inbox, post), url)
        note.refresh_from_db()
        self.assertIsNotNone(note.read_at)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, "pending")
        self.assertEqual(self.browser.post(url, {"status": "accepted"}).status_code, 302)
        self.assertNotContains(self.browser.get(self.preview), "Respond to assignment")
        self.assertRedirects(self.browser.post(self.inbox, post),
                             reverse("admin:web_jobassignment_change", args=[self.assignment.pk]))

    def test_staff_shortcut_decline_and_replacement(self):
        self.inbox_fixture()
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{self.assignment.pk}/respond/",
                  {"status": "declined", "reason": "Unavailable"})
        self.browser.force_login(self.manager.user)
        note = self.manager.user.notifications.get(event_type="assignment_response")
        post = {"note": note.pk, "action": "workflow"}
        machine = self.assignment.job_equipment
        self.assertContains(self.browser.get(self.inbox), "Reassign technician")
        url = reverse("portal-workflow", args=["assign", machine.pk]) + "?purpose=inspection"
        self.assertRedirects(self.browser.post(self.inbox, post), url)
        self.client.force_authenticate(self.manager.user)
        self.post(S + f"services/{machine.pk}/assign/",
                  {"technician_id": self.t2.pk, "purpose": "inspection"}, 201)
        self.assertNotContains(self.browser.get(self.inbox), "Reassign technician")
        self.assertRedirects(self.browser.post(self.inbox, post),
                             reverse("admin:web_jobassignment_change", args=[self.assignment.pk]))

    def test_staff_shortcut_quote_permission_and_purpose(self):
        from web.staff_events import workflow_event

        self.inbox_fixture()
        quote = self.quote(self.report())
        quote.status, quote.decided_at = "approved", timezone.now()
        quote.save()
        workflow_event(self.owner, "quotation.approved", quote)
        for profile in (self.sales, self.manager):
            self.browser.force_login(profile.user)
            note = profile.user.notifications.get(event_type="quotation_decision")
            page = self.browser.get(self.inbox)
            result = self.browser.post(self.inbox, {"note": note.pk, "action": "workflow"})
            if profile == self.sales:
                self.assertNotContains(page, "Assign repair technician")
                self.assertRedirects(result, reverse("admin:web_quotation_change", args=[quote.pk]))
            else:
                self.assertContains(page, "Assign repair technician")
                url = reverse("portal-workflow", args=["assign", quote.job_equipment_id])
                self.assertRedirects(result, url + "?purpose=repair")
                self.assertEqual(self.browser.get(result.url).context["form"]["purpose"].value(), "repair")

    def test_staff_latest_visit_shortcut(self):
        self.inbox_fixture()
        self.browser.force_login(self.manager.user)
        start = (timezone.now() + timedelta(days=5)).replace(microsecond=0, hour=9)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        data = self.post(C + f"appointments/{visit.pk}/reschedule/",
                         {"date": str((start + timedelta(days=1)).date()), "reason": "Closed"}, 201)
        pk = data["id"]
        url = reverse("portal-workflow", args=["visit-review", pk])
        record = reverse("admin:web_reschedulerequest_change", args=[pk])
        notes = self.manager.user.notifications.filter(event_type="visit_request")
        original = notes.get()
        self.assertContains(self.browser.get(self.preview), "Review request", count=1)
        alt = start + timedelta(days=2)
        self.assertEqual(self.browser.post(url, {
            "action": "alternative", "date": str(alt.date()),
        }).status_code, 302)
        self.post(C + f"reschedules/{pk}/respond/", {"action": "accept_alternative"})
        latest = notes.exclude(pk=original.pk).get()
        # Equal timestamps use the same ID tie-breaker as inbox ordering.
        notes.update(created_at=original.created_at)
        self.assertContains(self.browser.get(self.preview), "Confirm appointment", count=1)
        page = self.browser.get(self.inbox).context["page"]
        actions = {n.pk: n.shortcut for n in page if n.event_type == "visit_request"}
        self.assertEqual(actions, {latest.pk: ("Confirm appointment", url), original.pk: None})
        self.assertContains(self.browser.get(self.preview), "View request", count=1)

        def click(note):
            return self.browser.post(self.inbox, {"action": "workflow", "note": note.pk})

        self.assertRedirects(click(latest), url)
        unread = self.browser.get(self.inbox, {"state": "unread"})
        self.assertEqual(
            [(n.pk, n.shortcut) for n in unread.context["page"] if n.event_type == "visit_request"],
            [(original.pk, None)],
        )
        self.assertRedirects(click(original), record)
        self.assertEqual(self.browser.post(url, {
            "action": "confirm", "start": alt.strftime("%Y-%m-%dT%H:%M:%S"),
            "end": (alt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
        }).status_code, 302)
        self.assertEqual(notes.count(), 2)
        self.assertNotContains(self.browser.get(self.inbox), "Confirm appointment")
        self.assertRedirects(click(latest), record)

    def test_staff_additional_event_recipients(self):
        from web.staff_events import admin_saved, workflow_event

        self.inbox_fixture()
        machine = self.assignment.job_equipment
        report = m.InspectionReport.objects.create(
            job_equipment=machine, technician=self.t1, inspected_at=timezone.now(),
            assignment=self.assignment, purpose="internal", finalized_at=timezone.now(),
        )
        workflow_event(self.t1.user, "inspection.finalized", report)
        self.staff_recipients("internal_finalized", self.manager, self.peer)
        purchase = m.InternalPurchaseReport.objects.create(
            job_equipment=machine, technician=self.t1, inspection_report=report,
            assignment=self.assignment, status="submitted", submitted_at=timezone.now(),
        )
        admin_saved(self.t1.user, purchase, False, [])
        self.staff_recipients("purchase_submitted", self.manager, self.peer)
        workflow_event(self.sales.user, "quotation.issued", self.quote(self.report()))
        self.staff_recipients("quotation_sent", self.manager, self.peer)

    def test_staff_shortcut_review_records(self):
        self.inbox_fixture()
        self.browser.force_login(self.manager.user)
        m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=2)
        rental = self.post(C + "rentals/", {"items": [{"id": "drill", "quantity": 1}]}, 201)
        start = timezone.now() + timedelta(days=4)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        request = self.post(C + f"appointments/{visit.pk}/reschedule/",
                            {"date": str((start + timedelta(days=2)).date()), "reason": "Closed"}, 201)
        for event, task, pk in (("rental_requested", "rental-review", rental["order_id"]),
                                ("visit_request", "visit-review", request["id"])):
            note = self.manager.user.notifications.get(event_type=event)
            self.assertRedirects(self.browser.post(self.inbox, {"note": note.pk, "action": "workflow"}),
                                 reverse("portal-workflow", args=[task, pk]))
        self.post(C + f"reschedules/{request['id']}/respond/", {"action": "withdraw"})
        self.assertNotContains(self.browser.get(self.inbox), "Review request")

    def test_staff_global_delivery_and_scope_change(self):
        self.inbox_fixture()
        for profile in (self.manager, self.sales):
            profile.region, profile.global_scope = None, True
            profile.save()
        self.remote.user.groups.add(Group.objects.get(name="Admin"))
        from web.staff_events import workflow_event

        workflow_event(self.owner, "customer.registered", self.co)
        workflow_event(self.other, "customer.registered", self.co2)
        rows = self.staff_recipients("customer_registered", self.manager, self.manager,
                                     self.sales, self.sales, self.peer, self.remote)
        self.browser.force_login(self.manager.user)
        page = self.browser.get(self.inbox)
        self.assertContains(page, self.co.name)
        self.assertContains(page, self.co2.name)
        note = rows.get(recipient=self.manager.user, destination_path=reverse(
            "admin:web_customercompany_change", args=[self.co2.pk]))
        post = {"action": "open", "note": note.pk}
        self.assertRedirects(self.browser.post(self.inbox, post), note.destination_path)
        self.manager.region, self.manager.global_scope = self.r, False
        self.manager.save()
        self.assertNotContains(self.browser.get(self.preview), self.co2.name)
        self.assertEqual(self.browser.post(self.inbox, post).status_code, 404)

    def test_staff_global_roles_and_private_assignment(self):
        self.inbox_fixture()
        for profile in (self.peer, self.remote, self.sales):
            profile.region, profile.global_scope = None, True
            profile.save()
        self.remote.user.groups.set([Group.objects.get(name="Admin")])
        self.post(C + "service-requests/", {"site_id": self.site.pk, "equipment_ids": [self.e.pk],
                                           "reviewed_requests": [self.assignment.job_equipment_id],
                                           "description": "QA global service request"}, 201)
        self.staff_recipients("service_requested", self.manager, self.peer, self.remote)
        self.browser.force_login(self.peer.user)
        self.assertContains(self.browser.get(self.preview), "New service request")
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{self.assignment.pk}/respond/", {"status": "accepted"})
        self.staff_recipients("assignment_response", self.manager)
        self.assertNotContains(self.browser.get(self.inbox), "Assignment accepted")
        self.peer.user.groups.set([Group.objects.get(name="Sales Executive")])
        self.assertNotContains(self.browser.get(self.inbox), "New service request")

    def staff_note(self, user, title, **extra):
        return m.Notification.objects.create(
            recipient=user, title=title, event_type="assignment", message="Inspect the crane",
            assignment=self.assignment, event_key="staff:" + title, **extra,
        )

    def test_staff_inbox_ownership_and_scope(self):
        self.inbox_fixture()
        own = self.staff_note(self.t1.user, "Private dispatch", destination_path="https://example.org/")
        for profile in (self.t2, self.peer, self.remote, self.sales):
            wrong = self.staff_note(profile.user, "Wrong recipient")
            self.browser.force_login(profile.user)
            for url in (self.inbox, self.preview, reverse("admin:index")):
                response = self.browser.get(url)
                self.assertNotContains(response, own.title)
                self.assertNotContains(response, wrong.title)
            for note in (own, wrong):
                for action in ("open", "read"):
                    self.assertEqual(self.browser.post(self.inbox, {
                        "action": action, "note": note.pk,
                    }).status_code, 404)
            self.browser.post(self.inbox, {"action": "all"})
            wrong.refresh_from_db()
            self.assertIsNone(wrong.read_at)
        own.refresh_from_db()
        self.assertIsNone(own.read_at)
        self.browser.force_login(self.t1.user)
        self.assertContains(self.browser.get(reverse("admin:index")), "Private dispatch")
        self.assertContains(self.browser.get(self.preview), "1 unread")
        self.assertRedirects(self.browser.post(self.inbox, {"action": "open", "note": own.pk}),
                             reverse("admin:web_jobassignment_change", args=[self.assignment.pk]))
        self.assertContains(self.browser.get(self.preview), "0 unread")
        self.t1.region = self.j
        self.t1.save()
        self.assertNotContains(self.browser.get(self.inbox), own.title)
        self.browser.force_login(self.manager.user)
        reply = self.staff_note(self.manager.user, "Assignment response")
        self.assertContains(self.browser.get(self.inbox), reply.title)
        self.manager.user.groups.clear()
        self.assertNotContains(self.browser.get(self.inbox), reply.title)

    def test_staff_inbox_filters_latest_and_read(self):
        self.inbox_fixture()
        notes = [self.staff_note(self.t1.user, f"Dispatch {i:02}") for i in range(27)]
        m.Notification.objects.filter(pk=notes[0].pk).update(created_at=timezone.now()-timedelta(days=8))
        other = self.staff_note(self.manager.user, "Manager only")
        menu = self.browser.get(self.preview)
        self.assertContains(menu, "27 unread")
        self.assertContains(menu, "Dispatch 26")
        self.assertNotContains(menu, "Dispatch 21")
        self.assertNotContains(menu, other.title)
        self.assertContains(self.browser.get(self.inbox, {"page": 2}), notes[0].title)
        self.assertEqual(self.browser.get(self.inbox, {"period": 7, "event": "assignment"})
                         .context["page"].paginator.count, 26)
        self.browser.post(self.inbox, {"note": notes[-1].pk, "action": "read"})
        # The header always previews the latest five, independent of inbox filters.
        read = self.browser.get(self.inbox, {"state": "read"}).context["page"]
        unread = self.browser.get(self.inbox, {"state": "unread"}).context["page"]
        self.assertEqual(list(read), [notes[-1]])
        self.assertEqual(unread.paginator.count, 26)
        self.assertNotIn(notes[-1], unread)
        self.browser.post(self.inbox, {"action": "all"})
        self.assertContains(self.browser.get(self.preview), "0 unread")
        other.refresh_from_db()
        self.assertIsNone(other.read_at)

    def test_staff_inbox_separation_and_csrf(self):
        self.inbox_fixture()
        self.assertEqual(Client().get(self.preview).status_code, 302)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.t1.user)
        self.assertEqual(browser.post(self.inbox, {"action": "all"}).status_code, 403)
        browser.force_login(self.owner)
        self.assertEqual(browser.get(self.inbox).status_code, 302)
        note = self.staff_note(self.owner, "Staff only")
        self.assertEqual(self.client.get(C + "notifications/").data["notifications"], [])
        self.post(C + "notifications/read/", {"read": True})
        note.refresh_from_db()
        self.assertIsNone(note.read_at)
        self.staff_note(self.t1.user, "Only technician")
        self.browser.force_login(self.staff)
        self.assertNotContains(self.browser.get(self.inbox), "Only technician")
        self.assertContains(self.browser.get(reverse("admin:web_notification_changelist")), "Only technician")

    def test_rental_decision_notifications(self):
        m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=5)
        for status, outcome in (("confirmed", "confirmed"), ("rejected", "declined")):
            self.client.force_authenticate(self.owner)
            order = self.post(C + "rentals/", {"items": [{"id": "drill", "quantity": 1}]}, 201)
            self.client.force_authenticate(self.staff)
            self.post(S + f"rentals/{order['order_id']}/review/",
                      {"status": status, "reason": "Unavailable" if status == "rejected" else ""})
            note = self.owner.notifications.get(title=f"Rental order {outcome}")
            self.assertEqual((note.event_type, note.destination_path), ("rental_decision", "/extras"))
            self.assertIn(order["id"], note.message)
            self.assertEqual("Unavailable" in note.message, status == "rejected")
            self.assertEqual(note.deliveries.get().destination, self.owner.email)
        self.assertFalse(self.other.notifications.exists())

    def test_appointment_notifications_and_stale_email(self):
        from web.management.commands.process_portal import send_notice

        machine, _ = self.machine_and_technician()
        start = (timezone.now() + timedelta(days=5)).replace(hour=20, minute=0, second=0)
        def schedule(begin, status):
            return m.ServiceAppointment.objects.create(
                job_equipment=machine, purpose="repair", status=status,
                scheduled_start=begin, scheduled_end=begin + timedelta(hours=2),
            )

        schedule(start - timedelta(days=10), "planned")
        schedule(start, "cancelled")
        self.assertFalse(self.owner.notifications.exists())
        visit = schedule(start, "planned")
        visit.save()
        note = self.owner.notifications.get(event_type="appointment_scheduled")
        self.assertEqual(note.title, "Repair appointment scheduled")
        self.assertIn("11:00 PM", note.message)
        self.assertIn((start + timedelta(days=1)).strftime("%d %B %Y at 01:00 AM"), note.message)
        self.assertIn("Asia/Riyadh", note.message)
        self.assertEqual(note.appointment, visit)
        self.assertEqual(note.destination_path, f"/maintenance?appointment={visit.pk}")
        delivery = note.deliveries.get()
        visit.schedule_version += 1
        visit.save()
        send_notice(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, "cancelled")
        self.assertFalse(mail.outbox)
        self.assertEqual(self.owner.notifications.count(), 1)

    def test_progress_notification_visibility_and_preferences(self):
        machine, _ = self.machine_and_technician()
        m.ContactPreferences.objects.update_or_create(company=self.co, defaults={"visits": False})
        self.client.force_authenticate(self.staff)
        for visibility, message in (("internal", "Private"), ("customer", "PO got"), ("customer", "")):
            self.post(S + f"services/{machine.pk}/progress/",
                      {"status": "awaiting_parts", "visibility": visibility, "message": message}, 201)
        machine.updates.first().save()
        self.client.force_authenticate(self.owner)
        notes = self.client.get(C + "notifications/").data["notifications"]
        self.assertEqual([n["message"] for n in notes],
                         ["Status: Awaiting parts", "Status: Awaiting parts\nPO got"])
        self.assertTrue(all(n["reference"] == machine.reference for n in notes))
        self.assertFalse(m.NotificationDelivery.objects.filter(notification__recipient=self.owner).exists())
        self.assertFalse(self.other.notifications.exists())

    def test_regional_catalog_and_manual_rental(self):
        item = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=2)
        m.RentalItem.objects.create(region=self.r, name="Empty", code="empty", available=0)
        m.RentalItem.objects.create(region=self.j, name="Lift", code="lift", available=4)
        self.assertEqual(
            [x["id"] for x in self.client.get(C + "rentals/").data["items"]], ["drill", "empty"]
        )
        for code in ["empty", "lift"]:
            self.post(C + "rentals/", {"items": [{"id": code, "quantity": 1}]}, 400)
        o = self.post(C + "rentals/", {"items": [{"id": "drill", "quantity": 2}]}, 201)
        self.assertEqual(o["status"], "processing")
        self.client.force_authenticate(self.staff)
        self.post(S + f"rentals/{o['order_id']}/review/", {"status": "confirmed"})
        item.refresh_from_db()
        self.assertEqual(item.available, 0)
        self.client.force_authenticate(self.owner)
        self.assertEqual([row["available"] for row in self.client.get(C + "rentals/").data["items"]], [0, 0])
        self.client.force_authenticate(self.other)
        self.assertFalse(self.client.get(C + "rentals/").data["orders"])

    def test_otp_delegation_and_revoke_old_tokens(self):
        r = self.post(C + "service-access/challenges/", {"email": "helper@example.com"}, 201)
        self.assertFalse(m.User.objects.filter(email="helper@example.com").exists())
        code = re.search(r"code (\d{4})", mail.outbox[-1].body)[1]
        path = C + f"service-access/challenges/{r['challenge']}/verify/"
        self.post(path, {"code": f"{(int(code)+1)%10000:04d}"}, 400)
        self.post(path, {"code": code})
        v = {
            "challenge": str(r["challenge"]),
            "email": "helper@example.com",
            "password": "secret-617x!new",
        }
        g = self.post(C + "service-access/", v, 201)
        self.post(C + "service-access/", v, 404)
        self.assertNotIn("password", g)
        self.client.force_authenticate(None)
        tokens = self.post(A + "login/", {"email": v["email"], "password": v["password"]})
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + tokens["access"])
        self.assertEqual(self.client.get(C + "service-requests/").status_code, 200)
        for path in ["billing/ledger/", "profile/", "account/", "rentals/", "service-access/"]:
            self.assertEqual(self.client.get(C + path).status_code, 403, path)
        self.post(
            C + "service-requests/",
            {"site_id": self.site2.pk, "description": "Repair my forklift"},
            404,
        )
        job = self.post(
            C + "service-requests/",
            {
                "site_id": self.site.pk,
                "equipment_ids": [self.e.pk],
                "description": "Repair my forklift",
                "photo": image(),
            },
            201,
            "multipart",
        )
        stored = m.ServiceJob.objects.get(pk=job["id"])
        self.assertEqual((stored.company, stored.requested_by.email), (self.co, v["email"]))
        self.assertEqual(stored.machines.get().equipment_snapshot["equipment_type"], "Crane")
        self.assertTrue(stored.request_photo.storage.exists(stored.request_photo.name))
        self.client.force_authenticate(self.owner)
        for enabled in [False, True]:
            self.assertEqual(
                self.client.patch(
                    C + f"service-access/{g['id']}/", {"is_enabled": enabled}, format="json"
                ).status_code,
                200,
            )
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + tokens["access"])
        self.assertEqual(self.client.get(C + "service-requests/").status_code, 401)
        self.post(A + "refresh/", {"refresh": tokens["refresh"]}, 401)

    def test_region_and_preferences(self):
        self.post(
            C + "sites/", {"name": "Main", "kind": "warehouse", "address": "Same region"}, 201
        )
        self.post(
            C + "sites/", {"name": "Remote", "region": self.j.pk, "address": "Other region"}, 400
        )
        flags = {
            "channels": {"email": False, "whatsapp": False, "sms": True},
            "topics": {"quotations": True, "visits": False, "payments": True},
        }
        self.assertEqual(
            self.client.put(C + "account/preferences/", flags, format="json").status_code, 200
        )
        self.assertEqual(self.client.get(C + "account/").data["account"]["preferences"], flags)

    def machine_and_technician(self):
        tech = m.EmployeeProfile.objects.create(
            user=self.staff, region=self.r, employee_id="T-001", job_title="Technician"
        )
        machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=tech
        )
        return machine, tech

    def report(self):
        machine, tech = self.machine_and_technician()
        return m.InspectionReport.objects.create(
            job_equipment=machine,
            technician=tech,
            inspected_at=timezone.now(),
            remarks="Repair required",
            status="pending_approval",
            submitted_at=timezone.now(),
        )

    def signed(self, report):
        self.client.force_authenticate(self.staff)
        return self.post(
            S + f"reports/inspection/{report.pk}/tablet-approval/",
            {
                "signer_name": self.co.contact_name,
                "customer_signature": image(),
                "technician_signature": image(),
            },
            fmt="multipart",
        )

    def test_customer_pending_actions_follow_records_and_deduplicate_notices(self):
        from customer.notices import notices_for, notify
        from customer.pending_actions import customer_actions

        report = self.report()
        quote = self.quote(report)
        for key in ("first", "second"):
            notify(self.co, "quotation_reminder", key, "Review", "", "/quotations", quotation=quote)
        actions = customer_actions(self.co)
        self.assertIn(("inspectionreport", report.pk), actions)
        self.assertIn(("quotation", quote.pk), actions)
        rows = [n for n in notices_for(self.co, actions) if n["category"] == "quotations"]
        self.assertEqual(sum(n["requires_action"] for n in rows), 1)
        self.co.account_holder.notifications.update(read_at=timezone.now())
        self.assertEqual(sum(n["requires_action"] for n in notices_for(self.co)
                             if n["category"] == "quotations"), 1)
        m.Quotation.objects.filter(pk=quote.pk).update(status="approved", decided_at=timezone.now())
        m.InspectionReport.objects.filter(pk=report.pk).update(purpose="internal")
        self.assertNotIn(("inspectionreport", report.pk), customer_actions(self.co))
        self.assertFalse(any(n["requires_action"] for n in notices_for(self.co)))

    def test_customer_pending_completion_card_is_scoped_without_publishing_pdf(self):
        machine, tech = self.machine_and_technician()
        card = m.JobCompletionCard.objects.create(
            job_equipment=machine, technician=tech, completed_at=timezone.now(), status="pending_approval",
        )
        for route in ("dashboard/", "notifications/"):
            actions = self.client.get(C + route).data["pending_actions"]
            self.assertIn(("jobcompletioncard", card.pk), [(a["kind"], a["id"]) for a in actions])
        self.assertEqual(self.client.get(C + "dashboard/").data["documents"], [])
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(C + "notifications/").data["pending_actions"], [])

    def test_admin_cannot_mark_work_completed_outside_completion_card_approval(self):
        machine, tech = self.machine_and_technician()
        job = machine.job
        extra_equipment = m.Equipment.objects.create(
            company=self.co, current_site=self.site, equipment_type=self.e.equipment_type,
        )
        second = m.JobEquipment.objects.create(
            job=job, equipment=extra_equipment, suffix="B", assigned_technician=tech,
        )
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "completion-manager@example.com", is_staff=True, is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="COMP-MGR")
        browser = Client()
        job_fields = {
            "company": job.company_id, "site": job.site_id, "region": job.region_id,
            "job_type": job.job_type, "description": job.description,
        }
        machine_fields = {"job": job.pk, "equipment": machine.equipment_id, "suffix": machine.suffix}
        error = "Approve the completion card to complete this work."
        for user in (manager, self.staff):
            browser.force_login(user)
            for model, obj, data in (
                ("servicejob", job, job_fields),
                ("jobequipment", machine, machine_fields),
            ):
                for action, args in (("add", []), ("change", [obj.pk])):
                    with self.subTest(role=user.pk, model=model, action=action):
                        url = reverse(f"admin:web_{model}_{action}", args=args)
                        response = browser.post(url, {**data, "status": "completed"})
                        self.assertFormError(response.context["adminform"].form, "status", error)
                obj.refresh_from_db()
                self.assertNotEqual(obj.status, "completed")

        self.client.force_authenticate(tech.user)
        for equipment, expected_job_complete in ((machine, False), (second, True)):
            card = m.JobCompletionCard.objects.create(
                job_equipment=equipment, technician=tech, completed_at=timezone.now(),
                work_summary="Test repair", final_condition="Operational",
                status="pending_approval", submitted_at=timezone.now(),
            )
            self.post(
                S + f"reports/completion/{card.pk}/tablet-approval/",
                {
                    "signer_name": self.co.contact_name, "customer_signature": image(),
                    "technician_signature": image(),
                },
                fmt="multipart",
            )
            equipment.refresh_from_db()
            job.refresh_from_db()
            self.assertEqual(self.owner.notifications.get(
                event_type="report_approved", job_equipment=equipment,
            ).title, "Job completion card approved")
            self.assertEqual(equipment.status, "completed")
            self.assertEqual(job.status == "completed", expected_job_complete)

        url = reverse("admin:web_jobequipment_change", args=[machine.pk])
        self.assertEqual(browser.post(url, {
            **machine_fields, "status": "completed", "planned_work": "Repair note",
        }).status_code, 302)

    def test_tablet_approval_and_private_published_report(self):
        report = self.report()
        url = S + f"reports/inspection/{report.pk}/tablet-approval/"
        self.post(url, {}, 403)
        self.client.force_authenticate(self.staff)
        self.post(
            url,
            {
                "signer_name": "Unregistered signer",
                "customer_signature": image(),
                "technician_signature": image(),
            },
            400,
            "multipart",
        )
        self.assertEqual(report.approvals.count(), 0)
        self.assertEqual(self.signed(report)["status"], "approved")
        self.assertEqual(
            set(report.approvals.values_list("signer_role", flat=True)), {"customer", "technician"}
        )
        self.post(url, {}, 400)
        document = self.post(S + f"documents/inspection/{report.pk}/publish/", {})
        self.assertEqual(
            self.post(S + f"documents/inspection/{report.pk}/publish/", {})["id"], document["id"]
        )
        self.assertEqual(self.owner.notifications.get(
            event_type="report_approved",
        ).title, "Inspection report approved")
        url = C + f"files/pdf/{document['id']}/"
        self.client.force_authenticate(self.owner)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF-"))
        self.assertEqual(
            self.client.get(C + "documents/").data["documents"][0]["source_status"], "approved"
        )
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def quote(self, report):
        return m.Quotation.objects.create(
            job_equipment=report.job_equipment,
            inspection_report=report,
            region=self.r,
            currency="SAR",
            customer_summary="Replace seals",
            estimated_completion_text="Two working days",
            status="sent",
            sent_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=4),
            number="Q-5",
        )

    def test_admin_inspection_revision_copies_findings_and_keeps_existing_signing_rules(self):
        report = self.report()
        now = timezone.now()
        report.assignment = m.JobAssignment.objects.create(
            job_equipment=report.job_equipment, technician=report.technician,
            purpose="inspection", assigned_by=self.staff, status="accepted", responded_at=now,
        )
        report.save(update_fields=["assignment"])
        finding = m.InspectionFinding.objects.create(
            report=report, component="Hose", condition="damaged", proposed_action="replace",
        )
        m.InspectionReport.objects.create(
            job_equipment=report.job_equipment, technician=report.technician,
            version=2, inspected_at=now, purpose="internal", finalized_at=now,
        )
        browser = Client()
        browser.force_login(self.staff)
        action = reverse("portal-workflow", args=["inspection-revision", report.pk])
        old_form = reverse("admin:web_inspectionreport_change", args=[report.pk])
        self.assertContains(browser.get(old_form), action)
        self.assertContains(browser.get(action), "Create a linked draft")
        self.assertFalse(m.InspectionReport.objects.filter(previous_version=report).exists())
        self.assertEqual(browser.post(action).status_code, 302)
        draft = m.InspectionReport.objects.get(previous_version=report)
        draft_form = reverse("admin:web_inspectionreport_change", args=[draft.pk])
        self.assertRedirects(browser.post(action), draft_form)
        self.assertEqual(draft.version, 3)
        self.assertEqual(draft.status, "draft")
        self.assertEqual(draft.assignment_id, report.assignment_id)
        self.assertEqual(draft.remarks, report.remarks)
        self.assertIsNone(draft.submitted_at)
        self.assertIsNone(draft.finalized_at)
        copied = draft.findings.get()
        self.assertNotEqual(copied.pk, finding.pk)
        self.assertEqual(copied.component, finding.component)
        self.assertFalse(draft.pdfs.exists())
        self.assertFalse(draft.approvals.exists())
        inspections = self.client.get(C + "quotations/").data["inspections"]
        self.assertEqual([row["id"] for row in inspections], [report.pk])

        self.client.force_authenticate(self.staff)
        signature_url = S + f"reports/inspection/{report.pk}/technician-signature/"
        self.post(signature_url, {"technician_signature": image()}, 201, fmt="multipart")
        self.assertFalse(draft.approvals.exists())
        submit_url = reverse("portal-workflow", args=["inspection-submit", draft.pk])
        self.assertEqual(browser.post(submit_url).status_code, 302)
        self.post(signature_url, {"technician_signature": image()}, 400, fmt="multipart")
        self.assertContains(browser.get(old_form), "Replaced by v3")

    def test_repair_assignment_shares_only_the_approved_quotation_inspection(self):
        report = self.report()
        m.InspectionFinding.objects.create(
            report=report, component="Hydraulic hose", condition="damaged", proposed_action="replace",
        )
        self.signed(report)
        quote = self.quote(report)
        newer = m.InspectionReport.objects.create(
            job_equipment=report.job_equipment, technician=report.technician,
            purpose="customer", version=2, status="approved", inspected_at=timezone.now(),
            remarks="Newer inspection only",
        )
        call_command("configure_portal_roles", stdout=StringIO())
        tech_user = m.User.objects.create_user(
            "repair-reader@example.com", is_staff=True, is_active=True, account_status="active",
        )
        tech_user.groups.add(Group.objects.get(name="Technician"))
        tech = m.EmployeeProfile.objects.create(user=tech_user, region=self.r, employee_id="REPAIR-READER")
        assignment = m.JobAssignment.objects.create(
            job_equipment=report.job_equipment, technician=tech, purpose="repair", assigned_by=self.staff,
        )
        other_job_machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=tech,
        )
        other_assignment = m.JobAssignment.objects.create(
            job_equipment=other_job_machine, technician=tech, purpose="repair",
            assigned_by=self.staff, status="accepted", responded_at=timezone.now(),
        )
        assignment_url = reverse("admin:web_jobassignment_change", args=[assignment.pk])
        report_url = reverse("portal-repair-inspection", args=[assignment.pk])
        pdf_url = reverse("portal-repair-inspection-pdf", args=[assignment.pk])
        browser = Client()
        browser.force_login(tech_user)
        self.assertNotContains(browser.get(assignment_url), report_url)
        self.assertEqual(browser.get(report_url).status_code, 404)
        assignment.status, assignment.responded_at = "accepted", timezone.now()
        assignment.save(update_fields=["status", "responded_at"])
        self.assertEqual(browser.get(report_url).status_code, 404)

        quote.status, quote.decided_at = "approved", timezone.now()
        quote.save(update_fields=["status", "decided_at"])
        self.assertContains(browser.get(assignment_url), report_url)
        page = browser.get(report_url)
        self.assertContains(page, "Inspection v1")
        self.assertContains(page, "Hydraulic hose")
        self.assertNotContains(page, newer.remarks)
        self.assertContains(page, pdf_url)
        self.assertEqual(browser.post(report_url).status_code, 405)
        response = browser.get(pdf_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF-"))
        self.assertIn("private", response["Cache-Control"])
        other_url = reverse("portal-repair-inspection", args=[other_assignment.pk])
        self.assertEqual(browser.get(other_url).status_code, 404)

        browser.force_login(self.staff)
        self.assertEqual(browser.get(report_url).status_code, 404)
        self.assertEqual(browser.get(pdf_url).status_code, 404)
        self.assertEqual(browser.get(
            reverse("admin:web_inspectionreport_change", args=[report.pk])
        ).status_code, 200)
        browser.force_login(tech_user)
        assignment.status = "reassigned"
        assignment.save(update_fields=["status"])
        self.assertNotContains(browser.get(assignment_url), report_url)
        self.assertEqual(browser.get(report_url).status_code, 404)
        self.assertEqual(browser.get(pdf_url).status_code, 404)

    def test_admin_quotation_revision_copies_lines_and_supersedes_only_on_issue(self):
        report = self.report()
        self.signed(report)
        finding = m.InspectionFinding.objects.create(
            report=report, component="Seal", condition="worn", proposed_action="replace",
        )
        quote = self.quote(report)
        m.QuotationLine.objects.create(
            quotation=quote, finding=finding, category="part", description="Replacement seal",
            quantity=2, unit_price=25, line_total=50,
        )
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "revision-manager@example.com", is_staff=True, is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="REV-MGR")
        browser = Client()
        browser.force_login(manager)
        action = reverse("portal-workflow", args=["quotation-revision", quote.pk])
        old_form = reverse("admin:web_quotation_change", args=[quote.pk])
        self.assertContains(browser.get(old_form), action)
        self.assertEqual(browser.post(action).status_code, 302)
        draft = m.Quotation.objects.get(previous_version=quote)
        self.assertRedirects(browser.post(action), reverse("admin:web_quotation_change", args=[draft.pk]))
        self.assertEqual(draft.version, 2)
        self.assertEqual(draft.status, "draft")
        self.assertIsNone(draft.number)
        self.assertIsNone(draft.sent_at)
        self.assertIsNone(draft.expires_at)
        self.assertFalse(draft.pdfs.exists())
        self.assertEqual(draft.lines.get().finding_id, finding.pk)
        self.assertEqual(draft.lines.get().line_total, 50)
        quote.refresh_from_db()
        self.assertEqual(quote.status, "sent")
        self.assertContains(browser.get(old_form), "Open v2")
        self.assertNotContains(browser.get(old_form), action)
        self.client.force_authenticate(self.owner)
        quotes = self.client.get(C + "quotations/").data["quotations"]
        self.assertEqual([row["id"] for row in quotes], [quote.pk])

        self.client.force_authenticate(manager)
        self.post(S + f"billing/quotation/{draft.pk}/issue/", {
            "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        })
        quote.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(quote.status, "superseded")
        self.assertEqual(draft.status, "sent")
        self.assertEqual(draft.number, quote.number)
        m.Quotation.objects.filter(pk=draft.pk).update(status="approved", decided_at=timezone.now())
        self.assertEqual(browser.post(reverse("portal-workflow", args=["quotation-revision", draft.pk])).status_code, 403)

    def test_quote_decision_and_verified_email_version(self):
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        doc = self.post(S + f"documents/quotation/{quote.pk}/publish/", {})
        self.client.force_authenticate(self.owner)
        self.post(
            C + f"quotations/{quote.pk}/decision/", {"version": 1, "decision": "approved"}, 400
        )
        queued = self.post(C + f"quotations/{quote.pk}/email/", {"version": 1}, 202)
        call_command("process_portal")
        email_req = m.QuoteEmailRequest.objects.get(pk=queued["id"])
        self.assertIsNotNone(email_req.sent_at)
        emails = [e for e in mail.outbox if e.attachments]
        self.assertEqual(emails[0].to, [self.owner.email])
        self.assertTrue(emails[0].attachments[0].content.startswith(b"%PDF-"))
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("portal-workflow", args=["quotation-reply", quote.pk]))
        self.assertContains(page, "Before you verify")
        self.assertContains(page, "Confirm the reply clearly accepts the quotation number and version")
        self.assertNotContains(page, "Compare the returned PDF with the original")
        self.client.force_authenticate(self.staff)
        url = S + f"quotations/{quote.pk}/verify-reply/"
        data = {
            "version": 1,
            "email_request": email_req.pk,
            "sender": self.other.email,
            "cc": "purchasing@example.com",
            "role": "Owner",
            "signer_name": self.co.contact_name,
            "purchase_order_note": "Confirmed company does not issue a PO",
        }

        def proof():
            return SimpleUploadedFile("original.eml", b"Customer reply", "message/rfc822")

        self.post(url, {**data, "email_evidence": proof()}, 400, "multipart")
        self.post(
            url, {**data, "sender": self.owner.email, "email_evidence": proof()}, 200, "multipart"
        )
        event = quote.approvals.get()
        self.assertEqual(
            (event.reviewed_document_id, event.document_sha256, event.created_by_id),
            (doc["id"], doc["sha256"], self.staff.pk),
        )
        self.client.force_authenticate(self.owner)
        self.post(
            C + f"quotations/{quote.pk}/decision/", {"version": 1, "decision": "rejected"}, 400
        )

    def test_signed_email_return_needs_technician_and_verified_sender(self):
        from web.staff_events import admin_saved

        self.inbox_fixture()
        report = self.report()
        self.client.force_authenticate(self.staff)
        self.post(
            S + f"reports/inspection/{report.pk}/technician-signature/",
            {"technician_signature": image()},
            201,
            "multipart",
        )
        doc = self.post(S + f"documents/inspection/{report.pk}/publish/", {})
        pdf = m.GeneratedDocument.objects.get(pk=doc["id"])
        with pdf.file.open("rb") as fp:
            signed = fp.read()
        row = m.EmailApprovalSubmission.objects.create(
            source_document=pdf,
            signing_user=self.owner,
            signer_name=self.co.contact_name,
            signer_email=self.owner.email,
            sender_email=self.other.email,
            received_at=timezone.now(),
            signed_pdf=SimpleUploadedFile("signed.pdf", signed, "application/pdf"),
            email_evidence=SimpleUploadedFile("reply.eml", b"Email evidence"),
        )
        admin_saved(self.staff, row, False, [])
        note = self.staff_recipients("signed_return", self.sales).get()
        self.browser.force_login(self.sales.user)
        self.assertContains(self.browser.get(self.preview), "Verify signed return")
        self.assertRedirects(
            self.browser.post(self.inbox, {"action": "workflow", "note": note.pk}),
            reverse("portal-workflow", args=["report-return", row.pk]),
        )
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("portal-workflow", args=["report-return", row.pk]))
        self.assertContains(page, "Before you verify")
        self.assertContains(page, "Compare the returned PDF with the original")
        self.assertNotContains(page, "Confirm the reply clearly accepts the quotation number and version")
        path = S + f"reports/email-returns/{row.pk}/verify/"
        self.post(path, {}, 400)
        row.sender_email = self.owner.email
        row.save()
        self.post(path, {})
        self.assertNotContains(self.browser.get(self.inbox), "Verify signed return")
        result = self.post(S + f"documents/inspection/{report.pk}/publish/", {})
        self.assertEqual(result["sha256"], doc["sha256"])
        self.assertEqual(report.approvals.filter(email_submission=row).count(), 1)

    def test_admin_model_datetime_fields_use_native_utc_controls(self):
        from django.contrib import admin
        from django.test import RequestFactory
        from zoneinfo import ZoneInfo

        from web.admin_fields import UTCDateTimeField

        request = RequestFactory().get("/admin/")
        request.user = self.staff
        expected = {
            m.ServiceAppointment: ("scheduled_start", "scheduled_end", "actual_arrival", "actual_end"),
            m.ServiceUpdate: ("estimated_completion", "event_at"),
            m.PendingServiceCharge: ("published_at", "settled_offline_at"),
            m.InternalPurchaseReport: ("submitted_at",),
            m.JobEquipment: ("estimated_completion", "started_at", "completed_at"),
            m.InspectionReport: ("inspected_at",),
            m.JobCompletionCard: ("completed_at",),
            m.Quotation: ("sent_at", "expires_at", "decided_at"),
            m.Invoice: ("issued_at",),
            m.EmailApprovalSubmission: ("received_at", "signed_at"),
            m.CustomerApprover: ("deactivated_at",),
            m.User: ("last_login", "date_joined"),
        }
        with timezone.override(ZoneInfo("Asia/Kolkata")):
            for model, names in expected.items():
                model_admin = admin.site.get_model_admin(model)
                obj = self.staff if model is m.User else None
                fields = model_admin.get_form(request, obj, change=obj is not None).base_fields
                for name in names:
                    with self.subTest(model=model.__name__, field=name):
                        field = fields[name]
                        self.assertIsInstance(field, UTCDateTimeField)
                        self.assertEqual(field.widget.input_type, "datetime-local")
                        self.assertTrue(field.label.endswith("(UTC)"))
                        value = field.clean("2026-12-12T10:17:00")
                        self.assertEqual(value.isoformat(), "2026-12-12T10:17:00+00:00")
                        self.assertIn("2026-12-12T10:17:00", field.widget.render(name, field.prepare_value(value)))
                        if not field.required:
                            self.assertIsNone(field.clean(""))

    def test_admin_appointment_time_edits_are_audited_and_blocked_by_open_requests(self):
        call_command("configure_portal_roles", stdout=StringIO())
        manager = m.User.objects.create_user(
            "scheduler@example.com", "Manager-test-582!", is_staff=True,
            is_active=True, account_status="active",
        )
        manager.groups.add(Group.objects.get(name="Manager"))
        m.EmployeeProfile.objects.create(user=manager, region=self.r, employee_id="S1")
        machine, tech = self.machine_and_technician()
        start = (timezone.now() + timedelta(days=4)).replace(
            hour=10, minute=0, second=0, microsecond=123456,
        )
        end = start + timedelta(hours=1)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=start, scheduled_end=end,
        )
        browser = Client()
        browser.force_login(manager)
        url = reverse("admin:web_serviceappointment_change", args=[visit.pk])
        self.assertEqual(browser.get(url).context["adminform"].form["schedule_version"].value(), 1)
        new_start = start + timedelta(days=1)
        data = {
            "job_equipment": machine.pk, "technician": tech.pk,
            "purpose": visit.purpose, "status": "confirmed", "schedule_version": 1,
            "scheduled_start": f"{start.date()}T10:00:00",
            "scheduled_end": f"{end.date()}T11:00:00",
        }
        changed = {
            **data,
            "scheduled_start": f"{new_start.date()}T10:00:00",
            "scheduled_end": f"{new_start.date()}T11:00:00",
        }
        request = self.post(
            C + f"appointments/{visit.pk}/reschedule/",
            {"date": str((start + timedelta(days=2)).date()), "reason": "Site closed"},
            201,
        )
        response = browser.post(url, changed)
        self.assertFormError(
            response.context["adminform"].form, None,
            "This appointment has an open reschedule request. "
            "Use that request to change the scheduled times.",
        )
        audit_events = m.AuditEvent.objects.filter(
            action="visit.rescheduled", model_label="web.ServiceAppointment", record_id=visit.pk,
        )
        self.assertEqual(browser.post(url, data).status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(
            (visit.status, visit.scheduled_start, visit.schedule_version), ("confirmed", start, 1),
        )
        self.assertFalse(audit_events.exists())
        self.post(C + f"reschedules/{request['id']}/respond/", {"action": "withdraw"})

        self.assertEqual(browser.post(url, changed).status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, new_start.replace(microsecond=0))
        self.assertEqual(visit.schedule_version, 2)
        event = audit_events.get()
        self.assertEqual((event.actor, event.source), (manager, "admin"))
        self.assertEqual(event.changes, {
            "scheduled_start": {"from": start.isoformat(), "to": visit.scheduled_start.isoformat()},
            "scheduled_end": {"from": end.isoformat(), "to": visit.scheduled_end.isoformat()},
            "schedule_version": 2,
        })

        response = browser.post(url, data)
        self.assertFormError(
            response.context["adminform"].form, None,
            "The appointment schedule has changed. Reload this page and try again.",
        )
        visit.refresh_from_db()
        self.assertEqual(visit.schedule_version, 2)
        self.assertEqual(audit_events.count(), 1)

    def test_technician_can_view_appointment_with_overlap_warning_enabled(self):
        call_command("configure_portal_roles", stdout=StringIO())
        user = m.User.objects.create_user(
            "visit-technician@example.com", "Technician-test-582!",
            is_staff=True, is_active=True, account_status="active",
        )
        user.groups.add(Group.objects.get(name="Technician"))
        technician = m.EmployeeProfile.objects.create(
            user=user, region=self.r, employee_id="VISIT-TECH",
        )
        machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="A", assigned_technician=technician,
        )
        start = timezone.now() + timedelta(days=4)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=technician, purpose="maintenance",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        browser = Client()
        browser.force_login(user)
        response = browser.get(reverse("admin:web_serviceappointment_change", args=[visit.pk]))
        self.assertContains(response, "View service appointment")
        self.assertNotContains(response, "data-appointment-overlap-url")

    def test_admin_appointment_assignment_and_technician_choices(self):
        call_command("configure_portal_roles", stdout=StringIO())
        machine, _ = self.machine_and_technician()

        def employee(name, role="Technician", region=None, active=True, staff=True):
            user = m.User.objects.create_user(
                name + "@example.com", "Test-462!word", is_active=active,
                is_staff=staff, account_status="active",
            )
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            return m.EmployeeProfile.objects.create(user=user, region=region or self.r, employee_id=name)

        tech = employee("eligible")
        other = employee("other-tech")
        excluded = [employee(role, role=role) for role in ("Manager", "Admin", "Sales")]
        excluded += [employee("wrong-region", region=self.j),
                     employee("inactive", active=False), employee("non-staff", staff=False)]
        now = timezone.now()
        assignment = m.JobAssignment.objects.create(
            job_equipment=machine, purpose="inspection", technician=tech, assigned_by=self.staff,
        )
        for status in ("declined", "reassigned", "cancelled", "completed"):
            m.JobAssignment.objects.create(
                job_equipment=machine, purpose="inspection", technician=other,
                assigned_by=self.staff, status=status, responded_at=now, decline_reason="Test",
            )
        repair = m.JobAssignment.objects.create(
            job_equipment=machine, purpose="repair", technician=other, assigned_by=self.staff,
            status="accepted", responded_at=now,
        )
        browser = Client()
        browser.force_login(self.staff)
        add = reverse("admin:web_serviceappointment_add")
        params = {"choice_job_equipment": machine.pk, "choice_purpose": "inspection"}

        def fields(url=add, **choices):
            return browser.get(url, choices or params).context["adminform"].form.fields

        form_fields = fields()
        self.assertEqual(set(form_fields["assignment"].queryset), {assignment})
        self.assertIn(assignment.get_status_display(), form_fields["assignment"].label_from_instance(assignment))
        self.assertEqual(set(form_fields["technician"].queryset), {tech, other})
        for employee_profile in excluded:
            with self.assertRaises(ValidationError):
                form_fields["technician"].clean(employee_profile.pk)
        self.assertEqual(set(fields(**{**params, "choice_purpose": "repair"})["assignment"].queryset), {repair})
        for status in ("pending", "accepted"):
            assignment.status = status
            assignment.responded_at = now if status == "accepted" else None
            assignment.save(update_fields=["status", "responded_at"])
            selected = fields(**params, choice_assignment=assignment.pk)
            self.assertEqual(list(selected["technician"].queryset), [tech])
            self.assertEqual(selected["technician"].widget.widget.attrs["data-select-sole"], "yes")
            self.assertIn(assignment.get_status_display(), selected["assignment"].label_from_instance(assignment))

        start = (now + timedelta(days=2)).replace(microsecond=0)
        data = {"job_equipment": machine.pk, "purpose": "inspection", "status": "planned",
                "scheduled_start": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "scheduled_end": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                "schedule_version": 1}
        # Optional manual selection and completely unassigned scheduling remain valid.
        for extra in ({}, {"technician": other.pk},
                      {"assignment": assignment.pk, "technician": tech.pk}):
            response = browser.post(add, {**data, **extra})
            self.assertEqual(response.status_code, 302)
        response = browser.post(add, {**data, "technician": excluded[0].pk})
        self.assertIn("technician", response.context["adminform"].form.errors)
        historical = m.ServiceAppointment.objects.get(assignment=assignment)
        assignment.status = "reassigned"
        assignment.save(update_fields=["status"])
        tech.user.is_active = False
        tech.user.save(update_fields=["is_active"])
        self.assertFalse(fields()["assignment"].queryset.exists())
        response = browser.post(add, {**data, "assignment": assignment.pk, "technician": tech.pk})
        self.assertIn("assignment", response.context["adminform"].form.errors)
        edit = reverse("admin:web_serviceappointment_change", args=[historical.pk])
        saved = browser.get(edit).context["adminform"].form.fields
        self.assertEqual(list(saved["assignment"].queryset), [assignment])
        self.assertEqual(list(saved["technician"].queryset), [tech])
        self.assertEqual(browser.post(edit, {**data, "assignment": assignment.pk,
                                            "technician": tech.pk}).status_code, 302)

    def test_admin_amc_coverage_excludes_inactive_but_preserves_expired_and_saved(self):
        machine, _ = self.machine_and_technician()
        today = timezone.localdate()

        def coverage(number, active):
            contract = m.AMCContract.objects.create(
                company=self.co, contract_number=number, status="expired",
                start_date=today - timedelta(days=90), end_date=today - timedelta(days=1),
            )
            return m.AMCEquipmentCoverage.objects.create(
                contract=contract, equipment=self.e, internal_reference=number,
                start_date=contract.start_date, end_date=contract.end_date, is_active=active,
            )

        expired = coverage("AMC-EXPIRED", True)
        inactive = coverage("AMC-INACTIVE", False)
        machine.amc_coverage = inactive
        machine.save(update_fields=["amc_coverage"])
        browser = Client()
        browser.force_login(self.staff)
        add = reverse("admin:web_jobequipment_add")
        params = {"choice_job": machine.job_id, "choice_equipment": self.e.pk}
        form = browser.get(add, params).context["adminform"].form
        self.assertEqual(list(form.fields["amc_coverage"].queryset), [expired])
        posted = type(form)(data={"job": machine.job_id, "equipment": self.e.pk,
                                  "amc_coverage": inactive.pk})
        with self.assertRaises(ValidationError):
            posted.fields["amc_coverage"].clean(inactive.pk)
        edit = reverse("admin:web_jobequipment_change", args=[machine.pk])
        self.assertEqual(set(browser.get(edit).context["adminform"].form.fields["amc_coverage"].queryset),
                         {expired, inactive})
        inactive.is_active = True
        inactive.save(update_fields=["is_active"])
        self.assertEqual(set(browser.get(add, params).context["adminform"].form.fields["amc_coverage"].queryset),
                         {expired, inactive})

    def test_admin_duplicate_appointment_validation_and_reschedule(self):
        machine, tech = self.machine_and_technician()
        tech.user.groups.add(Group.objects.get_or_create(name="Technician")[0])
        start = (timezone.now() + timedelta(days=4)).replace(hour=10, minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
        existing = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance", status="planned",
            scheduled_start=start, scheduled_end=end,
        )
        browser = Client()
        browser.force_login(self.staff)
        add = reverse("admin:web_serviceappointment_add")
        def times(begin, finish):
            return {"scheduled_start": begin.strftime("%Y-%m-%dT%H:%M:%S"),
                    "scheduled_end": finish.strftime("%Y-%m-%dT%H:%M:%S")}
        data = {"job_equipment": machine.pk, "technician": tech.pk, "purpose": "maintenance",
                "status": "planned", "schedule_version": 1,
                **times(start + timedelta(minutes=30), end + timedelta(minutes=30))}
        for status in ("planned", "confirmed", "in_progress"):
            response = browser.post(add, {**data, "status": status})
            self.assertContains(response, "Scheduling conflict with appointment #")
        self.assertEqual(m.ServiceAppointment.objects.count(), 1)
        for extra in (
            {"status": "cancelled"}, {"purpose": "inspection"}, {"technician": ""},
            times(end, end + timedelta(hours=1)),
        ):
            self.assertEqual(browser.post(add, {**data, **extra}).status_code, 302)
        later = m.ServiceAppointment.objects.get(scheduled_start=end)
        edit = reverse("admin:web_serviceappointment_change", args=[later.pk])
        self.assertContains(browser.post(edit, data), "Scheduling conflict with appointment #")
        later.refresh_from_db()
        self.assertEqual(later.scheduled_start, end)
        # Existing appointments are not considered conflicts with themselves.
        self.assertEqual(browser.post(edit, {**data, **times(end, end + timedelta(hours=1))}).status_code, 302)
        mover = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=start + timedelta(days=1), scheduled_end=end + timedelta(days=1),
        )
        r = self.post(C + f"appointments/{mover.pk}/reschedule/",
                      {"date": str(start.date()),
                       "reason": "Change visit"}, 201)
        self.client.force_authenticate(self.staff)
        action = S + f"reschedules/{r['id']}/review/"
        response = self.client.post(action, {"action": "confirm", "start": start.isoformat(),
                                             "end": end.isoformat()}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Scheduling conflict", str(response.data))
        mover.refresh_from_db()
        self.assertEqual(mover.scheduled_start, start + timedelta(days=1))
        self.assertEqual(m.RescheduleRequest.objects.get(pk=r["id"]).status, "pending")

    def test_admin_assignment_feedback_distinguishes_new_duplicate_and_reassignment(self):
        group = Group.objects.get_or_create(name="Technician")[0]
        machine, _ = self.machine_and_technician()
        technicians = []
        for i in range(2):
            user = m.User.objects.create_user(
                f"dispatch-{i}@example.com", "Test-462!word",
                is_active=True, is_staff=True, account_status="active",
            )
            user.groups.add(group)
            technicians.append(m.EmployeeProfile.objects.create(
                user=user, region=self.r, employee_id=f"DISPATCH-{i}",
            ))
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("portal-workflow", args=["assign", machine.pk])
        data = {"technician_id": technicians[0].pk, "purpose": "inspection"}
        self.assertContains(browser.post(url, data, follow=True), "Technician assigned successfully.")
        self.assertContains(browser.post(url, data, follow=True), "This technician is already assigned")
        self.assertEqual(machine.assignments.count(), 1)
        self.assertContains(browser.post(url, {**data, "technician_id": technicians[1].pk,
                                               "reason": "Handoff"}, follow=True),
                            "Technician reassigned successfully.")
        self.assertEqual(machine.assignments.count(), 2)
        self.assertContains(browser.post(url, {**data, "purpose": "repair"}, follow=True),
                            "Technician assigned successfully.")
        self.assertEqual(machine.assignments.count(), 3)

    def test_admin_appointment_overlap_warning_is_advisory(self):
        machine, tech = self.machine_and_technician()
        tech.user.groups.add(Group.objects.get_or_create(name="Technician")[0])
        start = (timezone.now() + timedelta(days=4)).replace(
            hour=10, minute=0, second=0, microsecond=0,
        )
        end = start + timedelta(hours=1)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=start, scheduled_end=end, status="confirmed",
        )
        m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=end, scheduled_end=end + timedelta(hours=1), status="cancelled",
        )
        browser = Client()
        browser.force_login(self.staff)
        check = reverse("portal-appointment-overlap")
        add = reverse("admin:web_serviceappointment_add")
        self.assertContains(browser.get(add), "data-appointment-overlap-url")
        params = {
            "technician": tech.pk, "status": "confirmed",
            "scheduled_start": f"{start.date()}T10:30:00",
            "scheduled_end": f"{end.date()}T11:30:00",
        }
        conflicts = browser.get(check, params).json()["conflicts"]
        self.assertEqual(len(conflicts), 1)
        self.assertIn(machine.reference, conflicts[0])
        self.assertIn("10:00", conflicts[0])
        self.assertEqual(browser.get(check, {**params, "appointment_id": visit.pk}).json(), {
            "conflicts": [],
        })
        self.assertEqual(browser.get(check, {**params, "scheduled_start": f"{start.date()}T11:00:00"}).json(), {
            "conflicts": [],
        })
        self.assertEqual(m.ServiceAppointment.objects.count(), 2)

        request = self.post(
            C + f"appointments/{visit.pk}/reschedule/",
            {"date": str((start + timedelta(days=1)).date()), "reason": "Site unavailable"},
            201,
        )
        review = reverse("portal-workflow", args=["visit-review", request["id"]])
        self.assertContains(browser.get(review), f'data-request-id="{request["id"]}"')
        self.assertEqual(browser.get(check, {
            "request_id": request["id"], "start": start.isoformat(), "end": end.isoformat(),
        }).json(), {"conflicts": []})

        other_machine = m.JobEquipment.objects.create(
            job=self.job(), equipment=self.e, suffix="B",
        )
        response = browser.post(add, {
            **params, "job_equipment": other_machine.pk, "purpose": "maintenance", "schedule_version": 1,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(m.ServiceAppointment.objects.count(), 3)
        self.assertEqual(len(browser.get(check, {
            "request_id": request["id"], "start": start.isoformat(), "end": end.isoformat(),
        }).json()["conflicts"]), 1)

    def test_service_progress_message_is_optional(self):
        machine, _ = self.machine_and_technician()
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("portal-workflow", args=["service-progress", machine.pk])
        response = browser.get(url)
        self.assertFalse(response.context["form"].fields["message"].required)
        for extra in ({}, {"message": ""}, {"message": "Inspection finished"}):
            response = browser.post(url, {
                "status": "inspection", "visibility": "customer", **extra,
            })
            self.assertEqual(response.status_code, 302)
        self.assertEqual(list(machine.updates.order_by("pk").values_list("message", flat=True)),
                         ["", "", "Inspection finished"])
        self.client.force_authenticate(self.staff)
        self.post(S + f"services/{machine.pk}/progress/",
                  {"status": "scheduled", "visibility": "internal"}, 201)
        self.post(S + f"services/{machine.pk}/progress/",
                  {"status": "scheduled", "visibility": "internal", "message": ""}, 201)
        self.post(S + f"services/{machine.pk}/progress/",
                  {"status": "scheduled", "visibility": "internal", "message": "x" * 2501}, 400)
        self.assertEqual(machine.updates.count(), 5)
        machine.refresh_from_db()
        self.assertEqual(machine.status, "scheduled")
        self.assertEqual(machine.updates.first().message, "")
        self.assertFalse(browser.get(reverse("admin:web_serviceupdate_add")).context[
            "adminform"].form.fields["message"].required)

    def test_admin_visit_review_action_fields(self):
        machine, tech = self.machine_and_technician()
        start = (timezone.now() + timedelta(days=4)).replace(
            hour=10, minute=0, second=0, microsecond=0,
        )
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=tech, purpose="maintenance",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        r = self.post(C + f"appointments/{visit.pk}/reschedule/",
                      {"date": str((start + timedelta(days=1)).date()), "reason": "Site closed"}, 201)
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("portal-workflow", args=["visit-review", r["id"]])
        page = browser.get(url)
        self.assertContains(page, "web/visit-review-fields.js")
        for field in ("date", "start", "end", "notes"):
            self.assertContains(page, f'data-visit-field="{field}"')
        response = browser.post(url, {"action": "alternative"})
        self.assertIn("date", response.context["form"].errors)
        alt = start + timedelta(days=2)
        response = browser.post(url, {"action": "alternative", "date": str(alt.date()),
                                      "start": "invalid", "end": "invalid"})
        self.assertEqual(response.status_code, 302)
        request = m.RescheduleRequest.objects.get(pk=r["id"])
        self.assertEqual(request.status, "alternative")
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, start)
        response = browser.post(url, {"action": "confirm"})
        self.assertIn("start", response.context["form"].errors)
        self.assertIn("end", response.context["form"].errors)
        times = {"action": "confirm", "start": alt.strftime("%Y-%m-%dT%H:%M:%S"),
                 "end": (alt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                 "date": "invalid"}
        response = browser.post(url, times)
        self.assertContains(response, "Customer acceptance of the alternative date is required.")
        self.post(C + f"reschedules/{r['id']}/respond/", {"action": "accept_alternative"})
        self.assertEqual(browser.post(url, times).status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, alt)
        request.refresh_from_db()
        self.assertEqual(request.status, "accepted")
        second = self.post(C + f"appointments/{visit.pk}/reschedule/",
                           {"date": str((alt + timedelta(days=1)).date()), "reason": "Closed"}, 201)
        decline = reverse("portal-workflow", args=["visit-review", second["id"]])
        self.assertEqual(browser.post(decline, {"action": "reject"}).status_code, 302)
        self.assertEqual(m.RescheduleRequest.objects.get(pk=second["id"]).status, "rejected")
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, alt)

        decisions = self.owner.notifications.filter(event_type="reschedule_decision").order_by("pk")
        self.assertEqual([n.title for n in decisions], [
            "Alternative visit date proposed", "Visit rescheduled", "Reschedule request declined",
        ])
        self.assertIn(alt.strftime("%d %B %Y"), decisions[0].message)
        self.assertIn("01:00 PM to 02:00 PM", decisions[1].message)
        self.assertIn("remains unchanged", decisions[2].message)
        self.assertEqual(self.owner.notifications.filter(event_type="appointment_scheduled").count(), 1)

    def test_reschedule_keeps_original_until_staff_confirm(self):
        machine, tech = self.machine_and_technician()
        start = (timezone.now() + timedelta(days=4)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine,
            technician=tech,
            purpose="maintenance",
            scheduled_start=start,
            scheduled_end=start + timedelta(hours=1),
        )
        r = self.post(
            C + f"appointments/{visit.pk}/reschedule/",
            {"date": str((start + timedelta(days=1)).date()), "reason": "Site closed"},
            201,
        )
        action = S + f"reschedules/{r['id']}/review/"
        self.client.force_authenticate(self.staff)
        alt = start + timedelta(days=2)
        self.post(action, {"action": "alternative", "date": str(alt.date())})
        times = {
            "action": "confirm",
            "start": alt.isoformat(),
            "end": (alt + timedelta(hours=1)).isoformat(),
        }
        self.post(action, times, 400)
        self.client.force_authenticate(self.other)
        self.post(C + f"reschedules/{r['id']}/respond/", {"action": "accept_alternative"}, 404)
        self.client.force_authenticate(self.owner)
        self.post(C + f"reschedules/{r['id']}/respond/", {"action": "accept_alternative"})
        visit.refresh_from_db()
        self.assertEqual(visit.scheduled_start, start)
        self.client.force_authenticate(self.staff)
        self.post(action, times)
        visit.refresh_from_db()
        self.assertEqual((visit.scheduled_start, visit.schedule_version), (alt, 2))
        event = m.AuditEvent.objects.get(
            action="visit.rescheduled", model_label="web.ServiceAppointment", record_id=visit.pk,
        )
        self.assertEqual((event.actor, event.source), (self.staff, "api"))
        self.assertEqual(event.changes, {
            "scheduled_start": {"from": start.isoformat(), "to": alt.isoformat()},
            "scheduled_end": {
                "from": (start + timedelta(hours=1)).isoformat(),
                "to": (alt + timedelta(hours=1)).isoformat(),
            },
            "schedule_version": 2,
            "reschedule_request_id": r["id"],
        })

    def test_audit_same_number_notices_identify_each_revision(self):
        q = self.quote(self.report())
        old = q.pk
        m.Quotation.objects.filter(pk=old).update(status="superseded")
        q.pk = None
        q.previous_version_id = old
        q.version = 2
        q.save(force_insert=True)
        rows = self.client.get(C + "notifications/").data["notifications"]
        self.assertEqual(
            {n["destination_path"] for n in rows if n["event_type"] == "quotation_sent"},
            {f"/quotations?quotation={old}", f"/quotations?quotation={q.pk}"},
        )

    def test_audit_early_arrival_skips_to_next_visit(self):
        machine, tech = self.machine_and_technician()
        now = timezone.now()
        def visit(hours):
            return m.ServiceAppointment.objects.create(
                job_equipment=machine, technician=tech, purpose="repair", status="confirmed",
                scheduled_start=now + timedelta(hours=hours),
                scheduled_end=now + timedelta(hours=hours + 1),
            )

        first, second = visit(1), visit(4)

        def upcoming():
            return self.client.get(C + "services/").data["jobs"][0]["machines"][0]["next_appointment"]

        self.assertEqual(upcoming()["id"], first.pk)
        m.ServiceAppointment.objects.filter(pk=first.pk).update(actual_arrival=now)
        self.assertEqual(upcoming()["id"], second.pk)
        visits = self.client.get(C + "maintenance/").data["appointments"]
        arrived = next(v for v in visits if v["id"] == first.pk)
        self.assertTrue(arrived["has_arrived"])
        self.assertFalse(arrived["can_reschedule"])
        m.ServiceAppointment.objects.filter(pk=second.pk).update(actual_arrival=now, actual_end=now)
        self.assertIsNone(upcoming())

    def test_audit_company_identity_and_password_refresh(self):
        from rest_framework.test import APIClient

        client = APIClient()
        def login(password):
            return client.post(A + "login/", {"email": self.owner.email, "password": password}, format="json").json()

        old = login("Test-462!word")
        self.assertEqual(old["user"]["company_name"], self.co.name)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + old["access"])
        self.assertEqual(client.patch(C + "profile/", {"name": "Updated Company"}, format="json").status_code, 200)
        self.assertEqual(client.get(A + "me/").data["company_name"], "Updated Company")
        new_password = "Something!2026-542"
        result = client.post(C + "account/password/", {
            "current_password": "Test-462!word", "new_password": new_password,
        }, format="json")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(client.get(A + "me/").status_code, 401)
        client.credentials()
        self.assertEqual(client.post(A + "refresh/", {"refresh": old["refresh"]}).status_code, 401)
        fresh = login(new_password)
        self.assertEqual(client.post(A + "refresh/", {"refresh": fresh["refresh"]}).status_code, 200)

    def test_audit_chat_uses_invoice_units_without_changing_billing(self):
        from customer.chat import context

        charges = [{"balanceMinor": 15025, "currency": "SAR"}, {"balanceMinor": 1, "currency": "SAR"}]
        with patch("customer.chat.charges_for", return_value=charges):
            data = context(self.co)
        self.assertEqual(data["charges_awaiting_invoice"], [
            {"amount": "150.25", "currency": "SAR"}, {"amount": "0.01", "currency": "SAR"},
        ])
        self.assertEqual(charges[0]["balanceMinor"], 15025)
        self.assertFalse(data["balances_by_currency"])

    def test_dashboard_history_window_preserves_last_service_and_active_work(self):
        from datetime import datetime, timezone as dt_timezone

        # January 1 in Riyadh, still December 31 in UTC.
        now = datetime(2026, 12, 31, 22, tzinfo=dt_timezone.utc)
        older = m.Equipment.objects.create(
            company=self.co, current_site=self.site, equipment_type=self.e.equipment_type
        )
        for equipment, days in [(older, 400), (self.e, 1), (self.e, 0)]:
            m.JobEquipment.objects.create(
                job=self.job(), equipment=equipment, suffix="A", status="completed",
                completed_at=now - timedelta(days=days),
            )
        unassigned = self.job()
        active, _ = self.machine_and_technician()
        active.equipment_snapshot = {"equipment_type": "Original type"}
        active.save(update_fields=["equipment_snapshot"])
        public = now - timedelta(hours=1)
        for visibility, when in [("customer", public), ("internal", now)]:
            m.ServiceUpdate.objects.create(
                job_equipment=active, visibility=visibility, event_at=when, status="in_progress"
            )
        with patch("django.utils.timezone.now", return_value=now):
            data = self.client.get(C + "dashboard/").data
        self.assertEqual([x["completed"] for x in data["serviceActivity"]], [0, 0, 0, 0, 1, 1])
        self.assertEqual(data["serviceActivity"][-1]["month"], "Jan")
        last = {e["id"]: e["lastService"] for e in data["equipment"]}
        self.assertEqual(last[older.pk], (now + timedelta(hours=3, days=-400)).date())
        self.assertEqual(last[self.e.pk].isoformat(), "2027-01-01")
        self.assertEqual([j["id"] for j in data["activeJobs"]], [active.reference, str(unassigned.pk)])
        self.assertEqual(data["activeJobs"][0]["equipment"], "Original type")
        self.assertEqual(data["activeJobs"][0]["updatedAt"], public)

    def test_dashboard_queries_do_not_grow_per_visit_or_overdue_invoice(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        machine, tech = self.machine_and_technician()
        now = timezone.now()

        def add(index):
            start = now + timedelta(days=index)
            m.ServiceAppointment.objects.create(
                job_equipment=machine, technician=tech, purpose="repair", status="confirmed",
                scheduled_start=start, scheduled_end=start + timedelta(hours=1),
            )
            invoice = self.invoice(f"PERF-{index}")
            m.Invoice.objects.filter(pk=invoice.pk).update(
                issue_date=now.date() - timedelta(days=5), due_date=now.date() - timedelta(days=2)
            )

        def measure(count):
            with CaptureQueriesContext(connection) as queries:
                data = self.client.get(C + "dashboard/").data
            self.assertEqual(len(data["appointments"]), count)
            self.assertEqual(sum(i["overdue"] for i in data["invoices"]), count)
            self.assertEqual(sum(a["kind"] == "invoice" for a in data["pending_actions"]), count)
            return len(queries)

        add(1)
        self.client.get(C + "dashboard/")
        baseline = measure(1)
        for index in range(2, 7):
            add(index)
        self.assertLessEqual(measure(6), baseline)

    def test_ledger_statement_dashboard_and_chat_agree(self):
        from customer.chat import context

        invoice = self.invoice()
        self.client.force_authenticate(self.staff)
        self.post(
            S + f"invoices/{invoice.pk}/credit-notes/",
            {"number": "CN-30", "reason": "Adjustment", "amount": "30"},
            201,
        )
        pay = {
            "idempotency_key": str(uuid4()),
            "amount": "24.00",
            "method": "cash",
            "paid_at": timezone.now().isoformat(),
        }
        payment = self.post(S + f"invoices/{invoice.pk}/payments/", pay, 201)
        self.assertEqual(
            self.post(S + f"invoices/{invoice.pk}/payments/", pay)["id"], payment["id"]
        )
        self.post(S + f"invoices/{invoice.pk}/payments/", {**pay, "amount": "10.00"}, 400)
        self.post(S + f"billing/invoice/{invoice.pk}/void/", {"reason": "Duplicated"}, 400)
        self.client.force_authenticate(self.owner)
        data = self.client.get(C + "dashboard/").data["invoices"][0]
        self.assertEqual(
            (data["totalMinor"], data["paidMinor"], data["creditMinor"], data["balanceMinor"]),
            (10000, 2400, 3000, 4600),
        )
        self.assertEqual(
            context(self.co)["balances_by_currency"]["SAR"]["outstanding"], Decimal("46")
        )
        bill = self.client.get(C + "maintenance/").data["invoices"][0]
        self.assertEqual(
            (bill["total"], bill["paid"], bill["credited"], bill["outstanding"]),
            ("100.00", "24.00", "30.00", "46.00"),
        )
        with patch("customer.pdf.render_pdf", return_value=b"%PDF-test") as render:
            self.assertEqual(self.client.get(C + "billing/statement/").status_code, 200)
        rows = render.call_args.args[2]
        self.assertEqual(
            {(r[2], r[-1]) for r in rows[1:]},
            {("Invoice", "100.00"), ("Payment", "-24.00"), ("Credit CN-30", "-30.00")},
        )
        note = next(
            n
            for n in self.client.get(C + "notifications/").data["notifications"]
            if n["event_type"] == "credit_issued"
        )
        self.post(C + f"notifications/{note['id']}/read/", {"read": True})
        self.assertEqual(context(self.co2)["issued_invoices"], [])

    def test_rental_admin_requires_region_and_billing_action_works_in_staff_session(self):
        from django.contrib.auth.models import Permission
        from django.test import Client

        regional = m.User.objects.create_user(
            "counter@example.com",
            "staff-only",
            is_staff=True,
            is_active=True,
            account_status="active",
        )
        m.EmployeeProfile.objects.create(
            user=regional, region=self.r, employee_id="R-10", job_title="Rental counter"
        )
        regional.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="web",
                codename__in=["add_rentalitem", "view_rentalitem", "view_region"],
            )
        )
        browser = Client()
        browser.force_login(regional)
        url = reverse("admin:web_rentalitem_add")
        form = browser.get(url).context["adminform"].form
        self.assertEqual(list(form.fields)[0], "region")
        self.assertEqual(list(form.fields["region"].queryset), [self.r])
        data = {
            "region": self.j.pk,
            "code": "test",
            "name": "Drill",
            "category": "Tools",
            "available": 1,
            "is_active": "on",
        }
        self.assertEqual(browser.post(url, data).status_code, 200)
        self.assertFalse(m.RentalItem.objects.exists())
        self.assertEqual(browser.post(url, {**data, "region": self.r.pk}).status_code, 302)
        invoice = self.invoice()
        action = reverse("portal-workflow", args=["invoice-credit", invoice.pk])
        self.assertEqual(browser.get(action).status_code, 403)
        browser.force_login(self.staff)
        self.assertEqual(
            browser.post(
                action, {"number": "CN-admin", "reason": "Rate correction", "amount": "9.00"}
            ).status_code,
            302,
        )
        self.assertEqual(invoice.balance_due, Decimal("91.00"))

    def test_credit_against_draft_and_void_and_original_total(self):
        invoice = self.invoice()
        self.client.force_authenticate(self.staff)
        endpoint = S + f"invoices/{invoice.pk}/credit-notes/"
        self.post(endpoint, {"number": "CN-01", "amount": "25.00", "reason": "Incorrect rate"}, 201)
        invoice.total = Decimal("75.00")
        with self.assertRaises(ValidationError):
            invoice.save()
        invoice.refresh_from_db()
        self.assertEqual(invoice.total, Decimal("100.00"))
        for status in ("draft", "void"):
            other = m.Invoice.objects.create(
                company=self.co,
                job=self.job(),
                region=self.r,
                currency="SAR",
                status=status,
                issue_date=timezone.localdate(),
                due_date=timezone.localdate(),
                subtotal=50,
                total=50,
            )
            self.post(
                S + f"invoices/{other.pk}/credit-notes/",
                {"number": "CN-02", "amount": "5", "reason": "Correction"},
                400,
            )

    def test_dispatch_protects_assignments_and_internal_updates(self):
        from django.contrib.auth.models import Group, Permission

        group, _ = Group.objects.get_or_create(name="Technician")
        technician = m.User.objects.create_user(
            "tech@example.com",
            "tech-test-only",
            is_staff=True,
            is_active=True,
            account_status="active",
        )
        technician.groups.add(group)
        technician.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="web",
                codename__in=["respond_to_assignment", "add_serviceupdate"],
            )
        )
        employee = m.EmployeeProfile.objects.create(
            user=technician, region=self.r, employee_id="TECH-1", job_title="Technician"
        )
        machine = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="A")
        self.client.force_authenticate(self.staff)
        assign = self.post(
            S + f"services/{machine.pk}/assign/",
            {"technician_id": employee.pk, "purpose": "inspection"},
            201,
        )
        self.post(S + f"assignments/{assign['id']}/respond/", {"status": "accepted"}, 403)
        self.client.force_authenticate(technician)
        self.post(S + f"assignments/{assign['id']}/respond/", {"status": "accepted"})
        for visibility, note in [
            ("internal", "Internal supplier amount"),
            ("customer", "Inspection scheduled"),
        ]:
            self.post(
                S + f"services/{machine.pk}/progress/",
                {"status": "inspection", "visibility": visibility, "message": note},
                201,
            )
        self.client.force_authenticate(self.owner)
        visible = self.client.get(C + "services/").data["jobs"][0]["machines"][0]["updates"]
        self.assertEqual([row["message"] for row in visible], ["Inspection scheduled"])

    def test_monthly_summaries_backfill_missed_months_only_once(self):
        from datetime import date

        today = timezone.localdate()
        this_month = today.replace(day=1)
        last = (this_month - timedelta(days=1)).replace(day=1)
        first = (last - timedelta(days=1)).replace(day=1)
        contract = m.AMCContract.objects.create(
            company=self.co,
            start_date=first,
            end_date=this_month + timedelta(days=20),
            contract_number="AMC-9",
            status="active",
            service_interval_months=1,
        )
        coverage = m.AMCEquipmentCoverage.objects.create(
            contract=contract,
            equipment=self.e,
            internal_reference="C-001",
            start_date=first,
            end_date=contract.end_date,
        )
        machine, tech = self.machine_and_technician()
        machine.amc_coverage = coverage
        machine.save()
        time = timezone.now().replace(year=first.year, month=first.month, day=7, hour=8)
        m.ServiceAppointment.objects.create(
            job_equipment=machine,
            technician=tech,
            purpose="maintenance",
            status="completed",
            scheduled_start=time,
            scheduled_end=time + timedelta(hours=1),
            actual_end=time + timedelta(hours=1),
        )
        for _ in range(2):
            call_command("process_portal")
        self.assertEqual(contract.monthly_summaries.count(), 2)
        self.assertEqual(len(contract.monthly_summaries.get(month_start=first).visits), 1)
        self.assertEqual(len(contract.monthly_summaries.get(month_start=last).visits), 0)
        self.assertEqual(
            self.co.account_holder.notifications.filter(event_type="amc_summary").count(), 2
        )
        doc = contract.monthly_summaries.get(month_start=first)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(C + f"files/monthly/{doc.pk}/").status_code, 404)

    def test_approval_portal_requires_po_and_current_version(self):
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        self.client.force_authenticate(self.other)
        self.post(
            C + f"quotations/{quote.pk}/decision/", {"version": 1, "decision": "approved"}, 404
        )
        self.client.force_authenticate(self.owner)

        def po():
            return SimpleUploadedFile(
                "purchase-order.pdf", b"%PDF-1.4 approved order", "application/pdf"
            )

        self.post(
            C + f"quotations/{quote.pk}/decision/",
            {"version": 2, "decision": "approved", "purchase_order": po()},
            400,
            "multipart",
        )
        self.post(
            C + f"quotations/{quote.pk}/decision/",
            {"version": 1, "decision": "approved", "purchase_order": po()},
            200,
            "multipart",
        )
        self.assertTrue(quote.approvals.get().evidence_file)

    def test_regional_invoice_staff_cannot_credit_another_region(self):
        from django.contrib.auth.models import Permission

        user = m.User.objects.create_user(
            "billing@example.com", is_staff=True, is_active=True, account_status="active"
        )
        employee = m.EmployeeProfile.objects.create(
            user=user, employee_id="CRED-2", region=self.j, job_title="Accounts"
        )
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label="web", codename="add_creditnote")
        )
        i = self.invoice()
        self.client.force_authenticate(user)
        body = {"number": "CN-R", "reason": "Adjustment", "amount": "9.00"}
        url = S + f"invoices/{i.pk}/credit-notes/"
        self.post(url, body, 403)
        employee.region = self.r
        employee.save()
        self.client.force_authenticate(m.User.objects.get(pk=user.pk))
        self.post(url, body, 201)

    def test_challenge_locks_after_five_attempts_and_existing_owner_email_is_preserved(self):
        new_email = "new-recipient@example.com"

        def begin(email):
            result = self.post(C + "service-access/challenges/", {"email": email}, 201)
            code = re.search(r"code (\d{4})", mail.outbox[-1].body)[1]
            return str(result["challenge"]), code

        challenge, code = begin(new_email)
        url = C + f"service-access/challenges/{challenge}/verify/"
        for _ in range(5):
            self.post(url, {"code": f"{(int(code)+1)%10000:04d}"}, 400)
        self.post(url, {"code": code}, 404)
        self.assertFalse(m.User.objects.filter(email=new_email).exists())
        challenge, code = begin(self.other.email)
        self.post(C + f"service-access/challenges/{challenge}/verify/", {"code": code})
        self.post(
            C + "service-access/",
            {"challenge": challenge, "email": self.other.email, "password": "Test-only-379"},
            400,
        )
        self.other.refresh_from_db()
        self.assertTrue(self.other.check_password("Test-462!word"))

    def run_reminders(self, now, *args):
        out = StringIO()
        with patch("django.utils.timezone.now", return_value=now):
            call_command("process_staff_reminders", *args, stdout=out)
        return out.getvalue()

    def reminder_coverage(self, days):
        from web.staff_maintenance import local_day
        today = local_day(self.r)
        contract = m.AMCContract.objects.create(
            company=self.co, contract_number="PLAN", status="active",
            start_date=today - timedelta(days=60), end_date=today + timedelta(days=30),
        )
        return m.AMCEquipmentCoverage.objects.create(
            contract=contract, equipment=self.e, internal_reference="F100",
            start_date=contract.start_date, end_date=contract.end_date,
            next_service_due_date=today + timedelta(days=days),
        )

    def test_staff_reminder_dispatch_boundary_and_escalation(self):
        self.inbox_fixture()
        start = self.assignment.assigned_at
        self.run_reminders(start + timedelta(hours=11))
        self.staff_recipients("dispatch_due")
        self.assertIn("Would create 1", self.run_reminders(start + timedelta(hours=12), "--dry-run"))
        self.staff_recipients("dispatch_due")
        self.run_reminders(start + timedelta(hours=12))
        self.staff_recipients("dispatch_due", self.t1)
        self.staff_recipients("dispatch_late")
        self.assertContains(self.browser.get(self.preview), "Respond to assignment", count=1)
        self.run_reminders(start + timedelta(hours=24))
        self.staff_recipients("dispatch_late", self.manager)
        self.assertIn("Created 0", self.run_reminders(start + timedelta(hours=25)))
        self.assertFalse(m.NotificationDelivery.objects.exists())

    def test_staff_reminder_settings_and_closed_work(self):
        from django.core.management.base import CommandError
        import os
        self.inbox_fixture()
        now = self.assignment.assigned_at + timedelta(hours=4)
        with patch.dict(os.environ, STAFF_REMINDER_INTERVALS='{"assignment_hours": 4}'):
            self.run_reminders(now)
        self.staff_recipients("dispatch_due", self.t1)
        m.ServiceJob.objects.update(is_historical_import=True)
        self.run_reminders(now + timedelta(days=1))
        self.staff_recipients("dispatch_late")
        with patch.dict(os.environ, STAFF_REMINDER_INTERVALS='{"escalation_hours": 1}'):
            with self.assertRaises(CommandError):
                self.run_reminders(now)

    def test_staff_reminder_appointment_and_review(self):
        self.inbox_fixture()
        now = timezone.now()
        start = now + timedelta(hours=24)
        v = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            technician=self.t1, assignment=self.assignment, scheduled_start=start,
            scheduled_end=start + timedelta(hours=1),
        )
        self.post(C + f"appointments/{v.pk}/reschedule/",
                  {"date": str((start + timedelta(days=2)).date()), "reason": "Closed"}, 201)
        self.run_reminders(now)
        self.staff_recipients("visit_due", self.t1)
        self.run_reminders(start + timedelta(minutes=1))
        self.staff_recipients("visit_request", self.manager, self.peer, self.manager, self.peer)
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.preview), "Review request", count=1)
        self.run_reminders(start + timedelta(hours=2))
        self.staff_recipients("visit_late", self.manager, self.t1)
        m.ServiceAppointment.objects.update(actual_arrival=start, schedule_version=2)
        self.run_reminders(start + timedelta(hours=3))
        self.staff_recipients("visit_late", self.manager, self.t1)

    def test_staff_reminder_expiry_and_maintenance(self):
        self.inbox_fixture()
        now = timezone.now()
        c = self.reminder_coverage(7)
        self.run_reminders(now)
        self.staff_recipients("amc_expiry", self.manager, self.peer, self.sales)
        self.staff_recipients("amc_due", self.manager, self.peer)
        self.browser.force_login(self.sales.user)
        self.assertContains(self.browser.get(self.inbox), "AMC PLAN")
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.inbox), "Create maintenance job")
        self.run_reminders(now + timedelta(days=6))
        self.staff_recipients("amc_due", self.manager, self.peer, self.manager, self.peer)
        c.is_active = False
        c.save()
        for days in (15, 23, 30, 31):
            self.run_reminders(now + timedelta(days=days))
        self.staff_recipients("amc_expiry", *([self.manager, self.peer, self.sales] * 4))
        self.staff_recipients("amc_overdue")

    def test_staff_reminder_live_list_and_dispatch(self):
        self.inbox_fixture()
        now = timezone.now()
        c = self.reminder_coverage(-2)
        self.run_reminders(now)
        self.run_reminders(now)
        notes = self.staff_recipients("amc_overdue", self.manager, self.peer)
        url = reverse("staff-amc-overdue", args=[self.r.pk])
        plan = reverse("staff-amc-plan", args=[c.pk, c.next_service_due_date])
        for profile in (self.remote, self.sales, self.t1):
            self.browser.force_login(profile.user)
            self.assertEqual(self.browser.get(url).status_code, 404)
            self.assertEqual(self.browser.post(plan).status_code, 404)
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.inbox), "View overdue maintenance")
        self.assertRedirects(self.browser.post(self.inbox, {
            "action": "workflow", "note": notes.get(recipient=self.manager.user).pk,
        }), url)
        self.assertContains(self.browser.get(url), plan)
        self.assertContains(self.browser.get(plan), "Create job and continue")
        self.assertFalse(m.JobEquipment.objects.filter(amc_coverage=c).exists())
        result = self.browser.post(plan)
        machine = m.JobEquipment.objects.get(amc_coverage=c)
        self.assertRedirects(result, reverse("portal-workflow", args=["assign", machine.pk],
                                             query={"purpose": "repair"}))
        self.browser.post(plan)
        self.assertEqual(m.JobEquipment.objects.filter(amc_coverage=c).count(), 1)
        self.assertContains(self.browser.get(url), "Assign technician")
        a = m.JobAssignment.objects.create(job_equipment=machine, technician=self.t2,
                                            assigned_by=self.manager.user, purpose="repair")
        self.assertFalse(self.browser.get(url).context["rows"])
        self.run_reminders(now + timedelta(days=1))
        self.staff_recipients("amc_overdue", self.manager, self.peer)
        a.status, a.decline_reason, a.responded_at = "declined", "Busy", now
        a.save()
        self.assertContains(self.browser.get(url), "Reassign technician")
        self.run_reminders(now + timedelta(days=2))
        self.staff_recipients("amc_overdue", self.manager, self.peer, self.manager, self.peer)
        machine.status = "completed"
        machine.save()
        self.assertFalse(self.browser.get(url).context["rows"])
        c.next_service_due_date += timedelta(days=1)
        c.save()
        self.assertContains(self.browser.get(url), "Create maintenance job")
        self.assertEqual(self.browser.post(plan).status_code, 404)

    def test_staff_reminder_regional_digest_and_cycle(self):
        self.inbox_fixture()
        self.remote.region, self.remote.global_scope = None, True
        self.remote.save()
        self.peer.user.groups.set([Group.objects.get(name="Admin")])
        c = self.reminder_coverage(-1)
        e = m.Equipment.objects.create(company=self.co, current_site=self.site,
                                        equipment_type=self.e.equipment_type)
        m.AMCEquipmentCoverage.objects.create(
            contract=c.contract, equipment=e, internal_reference="F200", start_date=c.start_date,
            end_date=c.end_date, next_service_due_date=c.next_service_due_date,
        )
        now = timezone.now()
        self.run_reminders(now)
        rows = self.staff_recipients("amc_overdue", self.manager, self.peer, self.remote)
        self.assertIn("F100", rows.first().message)
        self.assertIn("F200", rows.first().message)
        self.remote.region, self.remote.global_scope = self.j, False
        self.remote.save()
        self.browser.force_login(self.remote.user)
        self.assertNotContains(self.browser.get(self.inbox), "F100")
        machine = self.assignment.job_equipment
        machine.amc_coverage = c
        machine.save()
        m.ServiceAppointment.objects.create(
            job_equipment=machine, purpose="maintenance", original_due_date=c.next_service_due_date,
            scheduled_start=now, scheduled_end=now + timedelta(hours=1),
        )
        from web.staff_maintenance import waiting, local_day
        def items():
            return [item.internal_reference for item, _, _ in waiting(self.r, local_day(self.r))]
        self.assertCountEqual(items(), ["F100", "F200"])
        m.JobAssignment.objects.create(job_equipment=machine, purpose="repair", technician=self.t2,
                                       assigned_by=self.manager.user)
        self.assertEqual(items(), ["F200"])

    def test_staff_reminder_no_stale_or_customer_waiting_request(self):
        self.inbox_fixture()
        now = timezone.now()
        start = now + timedelta(hours=8)
        v = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            technician=self.t1, assignment=self.assignment, scheduled_start=start,
            scheduled_end=start + timedelta(hours=1),
        )
        r = m.RescheduleRequest.objects.create(
            appointment=v, requested_by=self.owner, appointment_version=1,
            original_start=start, original_end=v.scheduled_end, proposed_date=start.date(),
            reason="Closed", status="alternative", alternative_date=start.date() + timedelta(days=2),
        )
        self.run_reminders(now + timedelta(days=1))
        self.staff_recipients("visit_request")
        m.RescheduleRequest.objects.filter(pk=r.pk).update(alternative_accepted_at=now)
        self.run_reminders(now + timedelta(days=1))
        self.staff_recipients("visit_request", self.manager, self.peer)
        m.ServiceAppointment.objects.update(schedule_version=2, status="cancelled")
        self.run_reminders(now + timedelta(days=2))
        self.staff_recipients("visit_request", self.manager, self.peer)
        self.staff_recipients("visit_late", self.manager, self.t1)

    def test_staff_reminder_superuser_dispatcher_only(self):
        self.inbox_fixture()
        other = m.User.objects.create_superuser("other-root@example.com", "Staff-test-582!")
        a = self.assignment
        a.assigned_by = self.staff
        a.save()
        now = a.assigned_at + timedelta(hours=25)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=a.job_equipment, assignment=a, technician=self.t1,
            purpose="inspection", created_by=other, scheduled_start=now - timedelta(hours=2),
            scheduled_end=now - timedelta(hours=1),
        )
        self.assertIn("dispatch_late: 1", self.run_reminders(now, "--dry-run"))
        self.assertFalse(self.staff.notifications.exists())
        self.run_reminders(now)
        self.assertIn("Created 0", self.run_reminders(now))
        self.assertEqual(m.Notification.objects.get(event_type="dispatch_late").recipient, self.staff)
        self.assertCountEqual(
            m.Notification.objects.filter(event_type="visit_late").values_list("recipient_id", flat=True),
            [self.staff.pk, self.t1.user_id],
        )
        self.assertFalse(other.notifications.exists())
        self.browser.force_login(self.staff)
        page = self.browser.get(self.inbox)
        self.assertContains(page, "Assignment still unanswered")
        self.assertContains(page, "Appointment overdue")
        for field, obj in (("appointment", visit), ("assignment", a)):
            note = self.staff.notifications.get(**{field: obj})
            self.assertRedirects(self.browser.post(self.inbox, {"action": "open", "note": note.pk}),
                                 reverse(f"admin:web_{obj._meta.model_name}_change", args=[obj.pk]))
        self.staff.is_superuser = False
        self.staff.save()
        self.assertNotContains(self.browser.get(self.inbox), "Assignment still unanswered")

    def test_staff_reminder_superuser_creator_without_assignment(self):
        self.inbox_fixture()
        now = timezone.now()
        v = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection", created_by=self.staff,
            scheduled_start=now - timedelta(hours=2), scheduled_end=now - timedelta(hours=1),
        )
        self.run_reminders(now)
        self.assertEqual(m.Notification.objects.get(event_type="visit_late").recipient, self.staff)
        self.staff.is_active = False
        self.staff.save()
        m.ServiceAppointment.objects.filter(pk=v.pk).update(schedule_version=2)
        self.run_reminders(now)
        self.assertEqual(m.Notification.objects.filter(event_type="visit_late").count(), 1)

    def test_staff_refinement_superuser_reassignment(self):
        self.inbox_fixture()
        a = self.assignment
        a.assigned_by = self.staff
        a.save()
        self.run_reminders(a.assigned_at + timedelta(hours=25))
        note = self.staff.notifications.get(event_type="dispatch_late")
        self.browser.force_login(self.staff)
        self.assertContains(self.browser.get(self.preview), "Reassign technician")
        self.assertContains(self.browser.get(self.inbox), "View assignment")
        url = reverse("portal-workflow", args=["assign", a.job_equipment_id],
                      query={"escalation": note.pk})
        self.assertRedirects(self.browser.post(self.inbox, {"action": "workflow", "note": note.pk}), url)
        form = self.browser.get(url).context["form"]
        self.assertTrue(form.fields["purpose"].disabled)
        self.assertTrue(form.fields["reason"].required)
        self.assertNotIn(self.t1, form.fields["technician_id"].queryset)
        self.browser.force_login(self.manager.user)
        self.assertEqual(self.browser.get(url).status_code, 404)
        self.browser.force_login(self.staff)
        data = {"purpose": "repair", "technician_id": self.t2.pk, "reason": "No response"}
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        a.refresh_from_db()
        self.assertEqual(a.status, "reassigned")
        self.assertEqual(a.replacement_assignment.technician, self.t2)
        self.assertEqual(a.replacement_assignment.purpose, "inspection")
        self.assertNotContains(self.browser.get(self.inbox), "Reassign technician")
        self.assertRedirects(self.browser.post(url, data), self.inbox)

    def test_staff_refinement_manager_stale_escalation(self):
        self.inbox_fixture()
        a = self.assignment
        self.run_reminders(a.assigned_at + timedelta(hours=25))
        self.browser.force_login(self.manager.user)
        note = self.manager.user.notifications.get(event_type="dispatch_late")
        url = reverse("portal-workflow", args=["assign", a.job_equipment_id],
                      query={"escalation": note.pk})
        self.assertContains(self.browser.get(url), "Reassign technician")
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{a.pk}/respond/", {"status": "accepted"})
        self.assertNotContains(self.browser.get(self.inbox), "Reassign technician")
        self.assertRedirects(self.browser.post(url, {"technician_id": self.t2.pk, "reason": "Late"}),
                             self.inbox)
        self.assertRedirects(self.browser.post(self.inbox, {"action": "workflow", "note": note.pk}),
                             reverse("admin:web_jobassignment_change", args=[a.pk]))
        a.refresh_from_db()
        self.assertEqual(a.status, "accepted")

    def test_staff_refinement_overdue_details(self):
        self.inbox_fixture()
        now = timezone.now()
        v = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, purpose="inspection",
            technician=self.t1, assignment=self.assignment,
            scheduled_start=now - timedelta(days=3, hours=1), scheduled_end=now - timedelta(days=3),
        )
        self.run_reminders(now)
        note = self.manager.user.notifications.get(event_type="visit_late")
        self.assertIn("Inspection · Technician: first", note.message)
        self.assertIn("3 days overdue when notified", note.message)
        self.assertIn("Asia/Riyadh", note.message)
        window = note.message.splitlines()[1]
        m.Notification.objects.filter(pk=note.pk).update(message=window)
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(self.inbox), "3 days overdue when notified")
        note.refresh_from_db()
        self.assertEqual(note.message, window)
        m.ServiceAppointment.objects.filter(pk=v.pk).update(schedule_version=2)
        self.assertNotContains(self.browser.get(self.inbox), "3 days overdue when notified")

    def attendance_fixture(self, purpose="repair"):
        self.inbox_fixture()
        a = self.assignment
        a.purpose = "inspection" if purpose == "inspection" else "repair"
        a.save()
        self.client.force_authenticate(self.t1.user)
        self.post(S + f"assignments/{a.pk}/respond/", {"status": "accepted"})
        now = timezone.now()
        self.visit = m.ServiceAppointment.objects.create(
            job_equipment=a.job_equipment, assignment=a, technician=self.t1, purpose=purpose,
            status="confirmed", scheduled_start=now - timedelta(minutes=5),
            scheduled_end=now + timedelta(hours=2),
        )
        self.detail = reverse("admin:web_serviceappointment_change", args=[self.visit.pk])
        self.stamp = reverse("staff-visit-attendance")

    def attendance_token(self, label):
        response = self.browser.get(self.detail)
        self.assertContains(response, label)
        self.assertContains(response, 'id="visit-attendance"')
        return re.search(r'name="visit" value="([^"]+)"', response.content.decode()).group(1)

    def test_visit_attendance_buttons_and_notifications(self):
        self.attendance_fixture()
        self.peer.user.groups.set([Group.objects.get(name="Admin")])
        self.remote.region, self.remote.global_scope = None, True
        self.remote.save()
        self.assertContains(self.browser.get(reverse("admin:web_serviceappointment_changelist")),
                            "Record arrival")
        token = self.attendance_token("Record arrival")
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now):
            self.assertRedirects(self.browser.post(self.stamp, {
                "visit": token, "actual_arrival": "2000-01-01", "actual_end": "2090-01-01",
            }), self.detail)
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.actual_arrival, now)
        self.assertIsNone(self.visit.actual_end)
        self.browser.post(self.stamp, {"visit": token})
        self.staff_recipients("service_progress", self.manager, self.peer, self.remote)
        self.assertContains(self.browser.get(self.detail), "Record departure")
        self.browser.force_login(self.peer.user)
        self.assertContains(self.browser.get(self.inbox), "Technician arrived on site")
        self.assertNotContains(self.browser.get(self.detail), "Record departure")
        self.browser.force_login(self.t1.user)
        leave = self.attendance_token("Record departure")
        end = now + timedelta(hours=2, minutes=15)
        with patch("django.utils.timezone.now", return_value=end):
            self.browser.post(self.stamp, {"visit": leave})
        self.browser.post(self.stamp, {"visit": leave})
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.actual_end, end)
        self.assertEqual(self.visit.status, "confirmed")
        self.assertContains(self.browser.get(self.detail), "2h 15m 00s")
        self.assertNotContains(self.browser.get(self.detail), "Record departure")
        rows = self.staff_recipients("service_progress", *([self.manager, self.peer, self.remote] * 2))
        self.assertEqual(rows.filter(message__contains="2h 15m 00s").count(), 3)
        self.assertFalse(self.owner.notifications.filter(event_type="service_progress").exists())
        self.assertEqual(m.AuditEvent.objects.filter(action__in=("appointment.arrival",
                         "appointment.departure"), actor=self.t1.user).count(), 2)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, "accepted")
        self.assertFalse(self.visit.job_equipment.completed_at)

    def test_visit_attendance_private_and_csrf(self):
        self.attendance_fixture("inspection")
        token = self.attendance_token("Record arrival")
        self.assertEqual(self.browser.get(self.stamp).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.t1.user)
        self.assertEqual(csrf.post(self.stamp, {"visit": token}).status_code, 403)
        self.assertEqual(self.browser.post(self.stamp, {"visit": token + "x"}).status_code, 404)
        for user in (self.t2.user, self.manager.user, self.staff, self.remote.user):
            self.browser.force_login(user)
            self.assertEqual(self.browser.post(self.stamp, {"visit": token}).status_code, 404)
        self.visit.refresh_from_db()
        self.assertIsNone(self.visit.actual_arrival)
        self.browser.force_login(self.t1.user)
        m.JobAssignment.objects.filter(pk=self.assignment.pk).update(status="reassigned")
        self.browser.post(self.stamp, {"visit": token})
        self.visit.refresh_from_db()
        self.assertIsNone(self.visit.actual_arrival)
        self.assertNotContains(self.browser.get(self.detail), "Record arrival")

    def test_visit_attendance_stale_and_ineligible(self):
        self.attendance_fixture("maintenance")
        token = self.attendance_token("Record arrival")
        visits = m.ServiceAppointment.objects.filter(pk=self.visit.pk)
        visits.update(schedule_version=2)
        self.browser.post(self.stamp, {"visit": token})
        self.visit.refresh_from_db()
        self.assertIsNone(self.visit.actual_arrival)
        for status in ("missed", "cancelled", "completed"):
            visits.update(status=status)
            self.assertNotContains(self.browser.get(self.detail), "Record arrival")
        visits.update(status="planned")
        m.RescheduleRequest.objects.create(
            appointment=self.visit, requested_by=self.owner, appointment_version=2,
            original_start=self.visit.scheduled_start, original_end=self.visit.scheduled_end,
            proposed_date=timezone.localdate() + timedelta(days=2), reason="Closed",
        )
        self.assertNotContains(self.browser.get(self.detail), "Record arrival")
        self.visit.reschedule_requests.update(status="withdrawn")
        with patch("django.utils.timezone.now", return_value=timezone.now() - timedelta(days=2)):
            self.assertNotContains(self.browser.get(self.detail), "Record arrival")
        visits.update(assignment=None)
        self.assertNotContains(self.browser.get(self.detail), "Record arrival")

    def test_visit_attendance_overnight_after_approval(self):
        self.attendance_fixture()
        token = self.attendance_token("Record arrival")
        self.browser.post(self.stamp, {"visit": token})
        self.visit.refresh_from_db()
        m.JobEquipment.objects.filter(pk=self.visit.job_equipment_id).update(
            status="completed", completed_at=timezone.now(),
        )
        leave = self.attendance_token("Record departure")
        end = self.visit.actual_arrival + timedelta(hours=26)
        with patch("django.utils.timezone.now", return_value=end):
            self.browser.post(self.stamp, {"visit": leave})
        self.assertContains(self.browser.get(self.detail), "26h 00m 00s")
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.job_equipment.status, "completed")

    def test_visit_attendance_stale_admin_and_early_arrival(self):
        from customer.records import visit_row
        from web.management.commands.process_portal import eligible
        from zoneinfo import ZoneInfo

        self.attendance_fixture()
        v = self.visit
        local = timezone.localtime(timezone.now(), ZoneInfo(self.r.timezone))
        now = (local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        v.scheduled_start = now + timedelta(minutes=10)
        v.scheduled_end = now + timedelta(hours=1)
        v.save()
        v.refresh_from_db()
        manager = Client()
        manager.force_login(self.manager.user)
        page = manager.get(self.detail)
        self.assertContains(page, 'name="attendance_revision"')
        revision = page.context["adminform"].form["attendance_revision"].value()
        data = {
            "job_equipment": v.job_equipment_id, "technician": v.technician_id,
            "assignment": v.assignment_id, "schedule_version": v.schedule_version,
            "scheduled_start": v.scheduled_start.strftime("%Y-%m-%dT%H:%M:%S"),
            "scheduled_end": v.scheduled_end.strftime("%Y-%m-%dT%H:%M:%S"),
            "status": "confirmed", "purpose": v.purpose, "attendance_revision": revision,
        }
        with patch("django.utils.timezone.now", return_value=now):
            csrf = Client(enforce_csrf_checks=True)
            csrf.force_login(self.t1.user)
            page = csrf.get(self.detail)
            token = re.search(r'name="visit" value="([^"]+)"', page.content.decode()).group(1)
            self.assertEqual(csrf.post(self.stamp, {
                "visit": token, "csrfmiddlewaretoken": csrf.cookies["csrftoken"].value,
            }).status_code, 302)
            v.refresh_from_db()
            self.assertFalse(visit_row(v)["can_reschedule"])
            self.assertFalse(eligible(m.Notification(appointment=v, event_type="upcoming_service")))
            self.client.force_authenticate(self.owner)
            self.post(C + f"appointments/{v.pk}/reschedule/",
                      {"date": str(now.date() + timedelta(days=2)), "reason": "Closed"}, 400)
        self.assertContains(manager.post(self.detail, data), "Reload to see the latest recorded times")
        v.refresh_from_db()
        self.assertEqual(v.actual_arrival, now)

    def test_visit_attendance_no_assignment_submission(self):
        from web.visit_attendance import button_token

        self.attendance_fixture()
        m.ServiceAppointment.objects.filter(pk=self.visit.pk).update(assignment=None)
        self.visit.refresh_from_db()
        for action in ("arrival", "departure"):
            response = self.browser.post(self.stamp, {"visit": button_token(self.visit, action)})
            self.assertRedirects(response, self.detail)
        self.visit.refresh_from_db()
        self.assertIsNone(self.visit.actual_arrival)
        self.assertIsNone(self.visit.actual_end)
        self.assertFalse(m.Notification.objects.filter(
            appointment=self.visit, event_key__contains=":attendance:",
        ).exists())

    def commercial_fixture(self):
        self.inbox_fixture()
        self.peer.user.groups.set([Group.objects.get(name="Admin")])
        self.browser.force_login(self.peer.user)
        return self.assignment.job_equipment

    def test_commercial_quote_deadlines(self):
        self.commercial_fixture()
        q = self.quote(self.report())
        now = q.expires_at - timedelta(hours=48)
        self.run_reminders(now - timedelta(seconds=1))
        self.assertIn("quotation_reminder: 2", self.run_reminders(now, "--dry-run"))
        self.staff_recipients("quotation_reminder")
        self.run_reminders(now)
        self.run_reminders(now)
        self.staff_recipients("quotation_reminder", self.manager, self.sales)
        self.staff_recipients("quotation_expired")
        self.run_reminders(q.expires_at)
        self.staff_recipients("quotation_expired", self.manager, self.peer)
        with patch("django.utils.timezone.now", return_value=q.expires_at):
            page = self.browser.get(self.inbox)
            self.assertContains(page, "Quotation expired")
            self.assertContains(page, "Create revision")
        self.browser.force_login(self.sales.user)
        self.assertContains(self.browser.get(self.inbox), "Awaiting customer response")

    def test_commercial_ignored_quotes(self):
        self.commercial_fixture()
        q = self.quote(self.report())
        self.run_reminders(q.expires_at + timedelta(days=8))
        for status in ("approved", "superseded", "rejected", "draft"):
            m.Quotation.objects.filter(pk=q.pk).update(status=status, decided_at=q.sent_at)
            self.run_reminders(q.expires_at - timedelta(hours=1))
            self.run_reminders(q.expires_at)
        self.staff_recipients("quotation_reminder")
        self.staff_recipients("quotation_expired")

    def test_commercial_balance(self):
        self.commercial_fixture()
        inv = self.invoice()
        now = timezone.now()
        m.Payment.objects.create(invoice=inv, amount=Decimal("30"), paid_at=now, method="cash")
        m.CreditNote.objects.create(invoice=inv, amount=Decimal("10"), number="CR",
                                    reason="Adjustment", created_by=self.staff)
        self.run_reminders(now + timedelta(days=1))
        rows = self.staff_recipients("payment_overdue", self.manager, self.peer)
        self.assertIn("SAR 60.00", rows.first().message)
        with patch("django.utils.timezone.now", return_value=now + timedelta(days=1)):
            self.assertContains(self.browser.get(self.inbox), "Record payment")
        m.Payment.objects.create(invoice=inv, amount=Decimal("60"), paid_at=now, method="cash")
        self.assertNotContains(self.browser.get(self.inbox), "Record payment")
        rows.delete()
        self.run_reminders(now + timedelta(days=2))
        self.staff_recipients("payment_overdue")

    def test_commercial_billing(self):
        machine = self.commercial_fixture()
        job = machine.job
        now = timezone.now()
        m.JobEquipment.objects.filter(pk=machine.pk).update(status="completed", completed_at=now)
        m.ServiceJob.objects.filter(pk=job.pk).update(status="completed", job_type="amc")
        self.run_reminders(now)
        self.staff_recipients("invoice_needed")
        m.ServiceJob.objects.filter(pk=job.pk).update(job_type="service")
        self.run_reminders(now)
        self.staff_recipients("invoice_needed", self.manager, self.peer)
        self.assertContains(self.browser.get(self.inbox), "Create invoice")
        m.Invoice.objects.create(company=self.co, region=self.r, job=job, currency="SAR",
                                 due_date=now.date())
        self.assertNotContains(self.browser.get(self.inbox), "Create invoice")

    def test_commercial_eta(self):
        machine = self.commercial_fixture()
        now = timezone.now()
        machines = m.JobEquipment.objects.filter(pk=machine.pk)
        machines.update(estimated_completion=now)
        self.run_reminders(now)
        self.staff_recipients("completion_late")
        self.run_reminders(now + timedelta(seconds=1))
        self.staff_recipients("completion_late", self.manager, self.peer)
        self.assertContains(self.browser.get(self.inbox), "Record progress")
        machines.update(estimated_completion=now + timedelta(days=2))
        self.assertNotContains(self.browser.get(self.inbox), "Record progress")
        machines.update(status="completed", completed_at=now)
        self.run_reminders(now + timedelta(days=3))
        self.staff_recipients("completion_late", self.manager, self.peer)
        self.assertFalse(m.Notification.objects.filter(recipient=self.owner, event_type="completion_late").exists())

    def test_commercial_email(self):
        from web.management.commands.process_portal import send_notice, send_quote
        from web.publication import publish
        self.commercial_fixture()
        inv = self.invoice()
        delivery = m.NotificationDelivery.objects.get(notification__invoice=inv, channel="email")
        delivery.attempt_count = 3
        delivery.save()
        pdf = publish(self.staff, "quotation", self.quote(self.report()).pk)
        row = m.QuoteEmailRequest.objects.create(document=pdf, recipient=self.owner.email, attempts=4)
        with patch("web.management.commands.process_portal.EmailMessage.send", return_value=0):
            send_notice(delivery.pk)
            self.staff_recipients("email_failed")
            m.NotificationDelivery.objects.filter(pk=delivery.pk).update(next_retry_at=None)
            send_notice(delivery.pk)
            self.staff_recipients("email_failed", self.peer)
            send_quote(row.pk)
        self.staff_recipients("email_failed", self.peer, self.peer)
        self.run_reminders(timezone.now())
        self.staff_recipients("email_failed", self.peer, self.peer)
        self.assertContains(self.browser.get(self.inbox), "Email delivery failed")
        self.peer.user.groups.set([Group.objects.get(name="Manager")])
        self.assertNotContains(self.browser.get(self.inbox), "Email delivery failed")

    def test_commercial_pdf(self):
        from web.publication import publish
        self.commercial_fixture()
        inv = self.invoice()
        with patch("web.publication.render_pdf", side_effect=OSError("hidden details")):
            for _ in range(2):
                with self.assertRaises(OSError):
                    publish(self.staff, "invoice", inv.pk)
        self.assertFalse(inv.pdfs.exists())
        rows = self.staff_recipients("document_failed", self.peer)
        self.assertNotIn("hidden details", rows.get().message)
        pdf = publish(self.staff, "invoice", inv.pk)
        m.GeneratedDocument.objects.filter(pk=pdf.pk).update(status="failed")
        self.assertIn("document_failed: 1", self.run_reminders(timezone.now(), "--dry-run"))
        self.run_reminders(timezone.now())
        self.run_reminders(timezone.now())
        self.staff_recipients("document_failed", self.peer, self.peer)

    def test_commercial_failed_approval_rolls_back(self):
        self.commercial_fixture()
        report = self.report()
        with patch("web.publication.render_pdf", side_effect=OSError("storage offline")):
            with self.assertRaises(OSError):
                self.signed(report)
        report.refresh_from_db()
        self.assertEqual(report.status, "pending_approval")
        self.assertFalse(report.approvals.exists())
        self.staff_recipients("document_failed", self.peer)

    def test_commercial_statement_and_summary(self):
        from zoneinfo import ZoneInfo
        from web.management.commands.process_portal import publish_month
        self.commercial_fixture()
        self.client.force_authenticate(self.owner)
        with patch("customer.pdf.render_pdf", side_effect=OSError("render failed")):
            with self.assertRaises(OSError):
                self.client.get(C + "billing/statement/")
        self.staff_recipients("document_failed", self.peer)
        coverage = self.reminder_coverage(2)
        start = timezone.localdate().replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        with patch("web.management.commands.process_portal.render_pdf", side_effect=OSError()):
            with self.assertRaises(OSError):
                publish_month(coverage.contract, self.co, ZoneInfo(self.r.timezone), start, end)
        self.assertFalse(m.AMCMonthlySummary.objects.filter(contract=coverage.contract).exists())
        self.staff_recipients("document_failed", self.peer, self.peer)

    def test_commercial_amc_pending_charges(self):
        self.commercial_fixture()
        draft, charges = self.draft_invoice_with_pending_charges()
        m.ServiceJob.objects.filter(pk=draft.job_id).update(status="completed", job_type="amc")
        self.run_reminders(timezone.now())
        self.staff_recipients("invoice_needed")
        draft.delete()
        self.run_reminders(timezone.now())
        self.staff_recipients("invoice_needed", self.manager, self.peer)
        m.PendingServiceCharge.objects.filter(pk__in=[c.pk for c in charges]).update(
            settled_offline_at=timezone.now(),
        )
        self.assertNotContains(self.browser.get(self.inbox), "Create invoice")

    def test_commercial_global_and_region_restrictions(self):
        machine = self.commercial_fixture()
        self.remote.global_scope = True
        self.remote.region = None
        self.remote.save()
        now = timezone.now()
        m.JobEquipment.objects.filter(pk=machine.pk).update(estimated_completion=now - timedelta(hours=1))
        self.run_reminders(now)
        self.staff_recipients("completion_late", self.manager, self.peer, self.remote)
        self.browser.force_login(self.remote.user)
        self.assertContains(self.browser.get(self.inbox), "Estimated completion passed")
        self.remote.global_scope = False
        self.remote.region = self.j
        self.remote.save()
        self.assertNotContains(self.browser.get(self.inbox), "Estimated completion passed")

    def reliability_visit(self):
        self.inbox_fixture()
        self.browser.force_login(self.manager.user)
        start = (timezone.now() + timedelta(days=5)).replace(hour=9, minute=0, second=0, microsecond=0)
        visit = m.ServiceAppointment.objects.create(
            job_equipment=self.assignment.job_equipment, assignment=self.assignment,
            technician=self.t1, purpose="inspection", status="planned",
            scheduled_start=start, scheduled_end=start + timedelta(hours=1),
        )
        self.edit_visit = reverse("admin:web_serviceappointment_change", args=[visit.pk])
        self.visit_data = {
            "job_equipment": visit.job_equipment_id, "technician": self.t1.pk,
            "assignment": self.assignment.pk, "purpose": "inspection", "status": "planned",
            "scheduled_start": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "scheduled_end": visit.scheduled_end.strftime("%Y-%m-%dT%H:%M:%S"),
            "schedule_version": 1,
        }
        return visit

    def check_mail_result(self, note, expected):
        from web.management.commands.process_portal import send_notice
        delivery = note.deliveries.get()
        before = len(mail.outbox)
        send_notice(delivery.pk)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, expected)
        self.assertEqual(len(mail.outbox), before + int(expected == "sent"))

    def test_reliability_admin_time_and_upcoming(self):
        from web.management.commands.process_portal import reminders
        visit = self.reliability_visit()
        m.ReminderPolicy.objects.update_or_create(
            region=self.r, reminder_type="upcoming_service", defaults={"days_offset": -10, "is_enabled": True},
        )
        reminders()
        old = self.owner.notifications.get(event_type="upcoming_service")
        self.assertEqual(old.destination_path, f"/maintenance?appointment={visit.pk}")
        start = visit.scheduled_start + timedelta(days=2)
        self.visit_data.update(scheduled_start=start.strftime("%Y-%m-%dT%H:%M:%S"),
                               scheduled_end=(start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        self.check_mail_result(old, "cancelled")
        self.check_mail_result(self.owner.notifications.get(event_type="appointment_scheduled"), "cancelled")
        note = self.owner.notifications.get(event_type="visit_changed")
        self.assertEqual(note.destination_path, f"/maintenance?appointment={visit.pk}")
        self.assertIn(visit.scheduled_start.strftime("%d %B %Y"), note.message)
        self.assertIn(start.strftime("%d %B %Y"), note.message)
        self.check_mail_result(note, "sent")
        reminders()
        self.check_mail_result(self.owner.notifications.exclude(pk=old.pk).get(event_type="upcoming_service"), "sent")
        self.visit_data.update(schedule_version=2)
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        self.assertEqual(self.owner.notifications.filter(event_type="visit_changed").count(), 1)

    def test_reliability_technician_and_cancellation(self):
        from customer.notices import notices_for
        self.reliability_visit()
        self.visit_data.update(technician=self.t2.pk, assignment="")
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        change = self.owner.notifications.get(event_type="visit_changed")
        self.assertIn("technician", change.message)
        self.assertEqual(notices_for(self.co)[0]["category"], "schedule")
        self.assertNotIn(self.t2.user.email, change.message)
        self.visit_data.update(status="cancelled")
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        cancel = self.owner.notifications.get(title="Appointment cancelled")
        self.assertEqual(cancel.destination_path, f"/maintenance?appointment={cancel.appointment_id}")
        self.check_mail_result(change, "cancelled")
        self.check_mail_result(cancel, "sent")
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        self.assertEqual(self.owner.notifications.filter(title="Appointment cancelled").count(), 1)

    def test_schedule_confirmation_history(self):
        visit = self.reliability_visit()
        start = visit.scheduled_start + timedelta(days=3)
        end = start + timedelta(hours=1)
        path = C + f"appointments/{visit.pk}/reschedule/"
        body = {"date": str(start.date()), "reason": "Closed"}
        self.post(path, {**body, "schedule_version": -1}, 400)
        pk = self.post(path, body, 201)["id"]
        url = reverse("portal-workflow", args=["visit-review", pk])
        self.assertEqual(self.browser.post(url, {
            "action": "confirm", "start": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%S"),
        }).status_code, 302)
        visit.refresh_from_db()
        expected = (visit.scheduled_start.isoformat(), visit.scheduled_end.isoformat())
        m.ServiceAppointment.objects.filter(pk=visit.pk).update(
            scheduled_start=start + timedelta(days=1), scheduled_end=end + timedelta(days=1))
        rows = self.client.get(C + "maintenance/").data["reschedule_requests"]
        row = next(r for r in rows if r["id"] == pk)
        self.assertEqual((row["confirmed_start"], row["confirmed_end"]), expected)

    def test_reliability_alternative_and_confirmation(self):
        from web.management.commands.process_portal import eligible
        visit = self.reliability_visit()
        alt = visit.scheduled_start + timedelta(days=2)
        pk = self.post(C + f"appointments/{visit.pk}/reschedule/",
                       {"date": str((alt - timedelta(days=1)).date()), "reason": "Closed"}, 201)["id"]
        url = reverse("portal-workflow", args=["visit-review", pk])
        self.assertEqual(self.browser.post(url, {"action": "alternative", "date": str(alt.date())}).status_code, 302)
        note = self.owner.notifications.get(event_type="reschedule_decision")
        self.assertTrue(eligible(note))
        feed = self.client.get(C + "notifications/").data
        self.assertEqual(note.destination_path, f"/maintenance?request={pk}")
        self.assertTrue(next(n for n in feed["notifications"] if n["id"] == note.pk)["requires_action"])
        self.post(C + f"reschedules/{pk}/respond/", {
            "action": "accept_alternative", "alternative_date": "2001-01-01"}, 400)
        self.post(C + f"reschedules/{pk}/respond/", {"action": "accept_alternative"})
        feed = self.client.get(C + "notifications/").data
        self.assertFalse(next(n for n in feed["notifications"] if n["id"] == note.pk)["requires_action"])
        self.check_mail_result(note, "cancelled")
        self.assertEqual(self.browser.post(url, {
            "action": "confirm", "start": alt.strftime("%Y-%m-%dT%H:%M:%S"),
            "end": (alt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),
        }).status_code, 302)
        self.assertFalse(self.owner.notifications.filter(event_type="visit_changed").exists())
        confirmation = self.owner.notifications.get(title="Visit rescheduled")
        self.assertEqual(confirmation.destination_path, f"/maintenance?request={pk}")
        self.assertTrue(eligible(confirmation))
        self.visit_data.update(schedule_version=2, status="cancelled",
                               scheduled_start=alt.strftime("%Y-%m-%dT%H:%M:%S"),
                               scheduled_end=(alt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        self.check_mail_result(confirmation, "cancelled")

    def test_reliability_withdrawn_proposal(self):
        visit = self.reliability_visit()
        day = visit.scheduled_start.date()
        pk = self.post(C + f"appointments/{visit.pk}/reschedule/",
                       {"date": str(day + timedelta(days=1)), "reason": "Closed"}, 201)["id"]
        url = reverse("portal-workflow", args=["visit-review", pk])
        for days in (2, 3):
            self.assertEqual(self.browser.post(url, {
                "action": "alternative", "date": str(day + timedelta(days=days)),
            }).status_code, 302)
        old, new = self.owner.notifications.filter(event_type="reschedule_decision").order_by("pk")
        self.check_mail_result(old, "cancelled")
        self.post(C + f"reschedules/{pk}/respond/", {"action": "withdraw"})
        self.check_mail_result(new, "cancelled")

    def test_schedule_notification_links_legacy_and_scope(self):
        visit = self.reliability_visit()
        day = visit.scheduled_start.date()
        first = self.post(C + f"appointments/{visit.pk}/reschedule/",
                          {"date": str(day + timedelta(days=1)), "reason": "First"}, 201)["id"]
        self.assertEqual(self.browser.post(reverse("portal-workflow", args=["visit-review", first]), {
            "action": "alternative", "date": str(day + timedelta(days=2)),
        }).status_code, 302)
        self.post(C + f"reschedules/{first}/respond/", {"action": "withdraw"})
        second = self.post(C + f"appointments/{visit.pk}/reschedule/",
                           {"date": str(day + timedelta(days=3)), "reason": "Second"}, 201)["id"]
        self.assertEqual(self.browser.post(reverse("portal-workflow", args=["visit-review", second]), {
            "action": "alternative", "date": str(day + timedelta(days=4)),
        }).status_code, 302)

        # Simulate existing records written before the fix.
        notes = self.owner.notifications.filter(event_type="reschedule_decision").order_by("pk")
        old, new = list(notes)
        self.assertEqual(new.destination_path, f"/maintenance?request={second}")
        scheduled = self.owner.notifications.get(event_type="appointment_scheduled")
        stamp = timezone.now()
        self.owner.notifications.filter(pk__in=[old.pk, new.pk, scheduled.pk]).update(
            destination_path="/maintenance", read_at=stamp,
        )
        missing = m.Notification.objects.create(recipient=self.owner, event_type="upcoming_service",
            event_key="old-unlinked", title="Old visit", message="No link", destination_path="/maintenance")
        wrong = m.Notification.objects.create(recipient=self.owner, event_type="reschedule_decision",
            event_key="reschedule:999999:alternative:2001-01-01:1",
            appointment=visit, title="Old proposal", message="Missing request", destination_path="/maintenance")
        foreign_job = m.ServiceJob.objects.create(company=self.co2, site=self.site2,
            region=self.j, job_type="service")
        foreign_e = m.Equipment.objects.create(company=self.co2, current_site=self.site2,
            equipment_type=self.e.equipment_type)
        foreign_machine = m.JobEquipment.objects.create(job=foreign_job, equipment=foreign_e, suffix="A")
        foreign_visit = m.ServiceAppointment.objects.create(job_equipment=foreign_machine,
            purpose="repair", status="planned", scheduled_start=visit.scheduled_start,
            scheduled_end=visit.scheduled_end)
        foreign_note = self.other.notifications.get(event_type="appointment_scheduled")
        # A wrong-recipient linked record must not be returned.
        wrong_recipient = m.Notification.objects.create(recipient=self.owner, event_type="visit_changed",
            event_key="wrong-recipient", appointment=foreign_visit, title="Wrong recipient",
            message="Wrong recipient", destination_path="/maintenance")
        rows = {n["id"]: n for n in self.client.get(C + "notifications/").data["notifications"]}
        expected = {old.pk: f"/maintenance?request={first}", new.pk: f"/maintenance?request={second}",
            scheduled.pk: f"/maintenance?appointment={visit.pk}", missing.pk: "/maintenance?tab=schedule",
            wrong.pk: f"/maintenance?appointment={visit.pk}"}
        for pk, destination in expected.items():
            self.assertEqual(rows[pk]["destination_path"], destination)
        self.assertTrue(rows[new.pk]["requires_action"])
        self.assertFalse(rows[old.pk]["requires_action"])
        self.assertNotIn(wrong_recipient.pk, rows)
        self.assertNotIn(foreign_note.pk, rows)
        old.refresh_from_db()
        self.assertEqual((old.destination_path, old.read_at), ("/maintenance", stamp))
        self.client.force_authenticate(self.other)
        foreign_rows = {n["id"]: n for n in self.client.get(C + "notifications/").data["notifications"]}
        self.assertEqual(foreign_rows[foreign_note.pk]["destination_path"],
                         f"/maintenance?appointment={foreign_visit.pk}")
        self.assertNotIn(new.pk, foreign_rows)

    def test_reliability_live_balance_and_settlement(self):
        from web.management.commands.process_portal import reminders
        first, second = self.invoice(), self.invoice("INV-2")
        day = timezone.localdate() - timedelta(days=4)
        m.Invoice.objects.filter(pk__in=[first.pk, second.pk]).update(issue_date=day, due_date=day)
        m.ReminderPolicy.objects.update_or_create(
            region=self.r, reminder_type="payment_overdue", defaults={"days_offset": 1, "is_enabled": True},
        )
        reminders()
        for inv, amount in ((first, 70), (second, 100)):
            m.Payment.objects.create(invoice=inv, amount=Decimal(amount), method="cash", paid_at=timezone.now())
        m.CreditNote.objects.create(invoice=first, number="CN-R", amount=Decimal("10"),
                                    reason="Discount", created_by=self.staff)
        notes = self.owner.notifications.filter(event_type="payment_overdue")
        self.check_mail_result(notes.get(invoice=first), "sent")
        self.assertIn("SAR 20.00", mail.outbox[-1].body)
        self.assertIn("SAR 100", notes.get(invoice=first).message)
        self.check_mail_result(notes.get(invoice=second), "cancelled")

    def test_reliability_pdf_failure_and_recovery(self):
        from django.core.management.base import CommandError
        from web.management.commands import process_portal as worker
        from web.publication import publish
        self.commercial_fixture()
        invoice = self.invoice()
        pdf = publish(self.staff, "quotation", self.quote(self.report()).pk)
        row = m.QuoteEmailRequest.objects.create(document=pdf, recipient=self.owner.email)
        end = timezone.localdate().replace(day=1) - timedelta(days=1)
        for name in ("PLAN-A", "PLAN-B"):
            m.AMCContract.objects.create(company=self.co, contract_number=name, status="active",
                                         start_date=end.replace(day=1), end_date=end)
        render = worker.render_pdf

        def fail_one(title, paragraphs, table, **kwargs):
            if "PLAN-A" in paragraphs[-1]:
                raise OSError("simulated failure")
            return render(title, paragraphs, table, **kwargs)

        with patch.object(worker, "render_pdf", side_effect=fail_one), self.assertLogs(worker.logger, "ERROR"):
            with self.assertRaisesMessage(CommandError, "summary=1"):
                call_command("process_portal")
        row.refresh_from_db()
        self.assertIsNotNone(row.sent_at)
        self.assertEqual(self.owner.notifications.get(invoice=invoice).deliveries.get().status, "sent")
        self.staff_recipients("document_failed", self.peer)
        self.assertEqual(m.AMCMonthlySummary.objects.get().contract.contract_number, "PLAN-B")
        call_command("process_portal")
        self.assertEqual(m.AMCMonthlySummary.objects.count(), 2)
        self.assertEqual(len([msg for msg in mail.outbox if msg.attachments]), 1)

    def test_reliability_worker_continues_after_errors(self):
        from django.core.management.base import CommandError
        from web.management.commands import process_portal as worker
        first, second = self.invoice(), self.invoice("INV-2")
        failed = self.owner.notifications.get(invoice=first).deliveries.get()
        send = worker.send_notice

        def fail_one(pk):
            if pk == failed.pk:
                raise RuntimeError("simulated error")
            return send(pk)

        with patch.object(worker, "monthly", side_effect=RuntimeError("stage failure")), \
                patch.object(worker, "send_notice", side_effect=fail_one), self.assertLogs(worker.logger, "ERROR"):
            with self.assertRaisesMessage(CommandError, "monthly=1, notice=1"):
                call_command("process_portal")
        self.assertEqual(self.owner.notifications.get(invoice=second).deliveries.get().status, "sent")
        failed.refresh_from_db()
        self.assertEqual(failed.status, "pending")

    def test_reliability_decline_then_new_request(self):
        from web.management.commands.process_portal import eligible
        visit = self.reliability_visit()
        for days in (1, 2):
            pk = self.post(C + f"appointments/{visit.pk}/reschedule/", {
                "date": str(visit.scheduled_start.date() + timedelta(days=days)), "reason": "Closed",
            }, 201)["id"]
            url = reverse("portal-workflow", args=["visit-review", pk])
            self.assertEqual(self.browser.post(url, {"action": "reject"}).status_code, 302)
            self.assertTrue(eligible(self.owner.notifications.filter(event_type="reschedule_decision").latest("pk")))
        old, new = self.owner.notifications.filter(event_type="reschedule_decision").order_by("pk")
        self.check_mail_result(old, "cancelled")
        self.check_mail_result(new, "sent")

    def handoff_assign(self, tech, purpose="inspection", code=201):
        self.client.force_authenticate(self.manager.user)
        return self.post(S + f"services/{self.assignment.job_equipment_id}/assign/", {
            "technician_id": tech.pk, "purpose": purpose, "reason": "Shift change",
        }, code)

    def handoff_answer(self, pk, tech, status="accepted"):
        self.client.force_authenticate(tech.user)
        self.post(S + f"assignments/{pk}/respond/", {"status": status, "reason": "Unavailable"})

    def test_handoff_warning_accept_and_manual_update(self):
        visit = self.reliability_visit()
        self.handoff_answer(self.assignment.pk, self.t1)
        url = reverse("portal-workflow", args=["assign", visit.job_equipment_id])
        page = self.browser.get(url)
        self.assertContains(page, "Update appointment", count=1)
        self.assertContains(page, self.edit_visit)
        self.assertContains(page, 'data-visit-purpose="inspection"')
        self.assertEqual(self.browser.post(url, {
            "technician_id": self.t2.pk, "purpose": "inspection", "reason": "Shift change",
        }).status_code, 302)
        new = self.assignment.replacement_assignment
        alerts = m.Notification.objects.filter(event_key__startswith="staff:v2:handoff:")
        self.assertFalse(alerts.exists())
        self.handoff_answer(new.pk, self.t2)
        note = alerts.get()
        self.assertEqual(note.recipient, self.manager.user)
        self.assertEqual(note.appointment_id, visit.pk)
        self.assertFalse(note.deliveries.exists())
        visit.refresh_from_db()
        self.assertEqual(visit.assignment_id, self.assignment.pk)
        self.assertEqual(visit.technician, self.t1)
        self.assertContains(self.browser.get(self.preview), "Update appointment")
        self.assertContains(self.browser.get(self.inbox), "Update appointment")
        payload = {"action": "open", "note": note.pk}
        self.browser.force_login(self.peer.user)
        self.assertEqual(self.browser.post(self.inbox, payload).status_code, 404)
        self.browser.force_login(self.manager.user)
        self.assertRedirects(self.browser.post(self.inbox, payload), self.edit_visit)
        self.visit_data.update(assignment=new.pk, technician=self.t2.pk,
                               attendance_revision=visit.updated_at.isoformat())
        start = visit.scheduled_start
        self.assertEqual(self.browser.post(self.edit_visit, self.visit_data).status_code, 302)
        visit.refresh_from_db()
        self.assertEqual((visit.assignment_id, visit.technician_id, visit.scheduled_start),
                         (new.pk, self.t2.pk, start))
        self.assertNotContains(self.browser.get(self.inbox), "Update appointment")
        self.assertTrue(self.owner.notifications.filter(event_type="visit_changed").exists())

    def test_handoff_decline_and_second_replacement(self):
        visit = self.reliability_visit()
        new = self.handoff_assign(self.t2)["id"]
        self.handoff_answer(new, self.t2, "declined")
        alerts = m.Notification.objects.filter(event_key__startswith="staff:v2:handoff:")
        self.assertFalse(alerts.exists())
        again = self.handoff_assign(self.t1)["id"]
        self.handoff_answer(again, self.t1)
        self.assertEqual(alerts.get().appointment_id, visit.pk)
        self.assertContains(self.browser.get(self.inbox), "Update appointment")
        self.handoff_assign(self.t2)
        self.assertNotContains(self.browser.get(self.inbox), "Update appointment")

    def test_handoff_other_purpose_history_and_unlinked(self):
        visit = self.reliability_visit()
        other = self.handoff_assign(self.t2, "repair")["id"]
        self.handoff_answer(other, self.t2)
        self.assertFalse(m.Notification.objects.filter(event_key__startswith="staff:v2:handoff:").exists())
        url = reverse("portal-workflow", args=["assign", visit.job_equipment_id])
        for changes in ({"status": "completed"}, {"status": "cancelled"}, {"status": "missed"},
                        {"status": "planned", "assignment": None},
                        {"assignment": self.assignment, "scheduled_start": timezone.now()-timedelta(days=2),
                         "scheduled_end": timezone.now()-timedelta(days=1)}):
            m.ServiceAppointment.objects.filter(pk=visit.pk).update(**changes)
            self.assertNotContains(self.browser.get(url), "Update appointment")

    def test_handoff_protect_on_site_technician(self):
        visit = self.reliability_visit()
        self.handoff_answer(self.assignment.pk, self.t1)
        m.ServiceAppointment.objects.filter(pk=visit.pk).update(actual_arrival=timezone.now())
        self.handoff_assign(self.t2, code=400)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, "accepted")
        m.ServiceAppointment.objects.filter(pk=visit.pk).update(actual_end=timezone.now())
        self.handoff_assign(self.t2)

    def test_handoff_issue_then_approve(self):
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        m.Quotation.objects.filter(pk=quote.pk).update(status="draft", sent_at=None, expires_at=None)
        m.QuotationLine.objects.create(quotation=quote, category="part", description="Seal",
                                        quantity=2, unit_price=25, line_total=50)
        machine = report.job_equipment
        m.JobEquipment.objects.filter(pk=machine.pk).update(status="inspection")
        self.client.force_authenticate(self.staff)
        self.post(S + f"billing/quotation/{quote.pk}/issue/", {
            "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        })
        machine.refresh_from_db()
        self.assertEqual(machine.status, "awaiting_approval")
        self.client.force_authenticate(self.owner)
        self.post(C + f"quotations/{quote.pk}/decision/", {
            "version": 1, "decision": "approved", "purchase_order": image(),
        }, fmt="multipart")
        machine.refresh_from_db()
        self.assertEqual(machine.status, "quotation_approved")

    def test_handoff_legacy_inspection_approval(self):
        report = self.report()
        self.signed(report)
        quote = self.quote(report)
        rows = m.JobEquipment.objects.filter(pk=quote.job_equipment_id)
        rows.update(status="inspection")
        self.client.force_authenticate(self.owner)
        self.post(C + f"quotations/{quote.pk}/decision/", {
            "version": 1, "decision": "approved", "purchase_order": image(),
        }, fmt="multipart")
        self.assertEqual(rows.get().status, "quotation_approved")

    def test_handoff_quote_preserves_progress(self):
        from customer.decisions import sync_quotation_work
        quote = self.quote(self.report())
        rows = m.JobEquipment.objects.filter(pk=quote.job_equipment_id)
        for stage in ("not_started", "scheduled", "awaiting_parts", "in_progress",
                      "on_hold", "completed", "cancelled"):
            rows.update(status=stage)
            for quote.status in ("sent", "approved", "rejected"):
                sync_quotation_work(quote)
                self.assertEqual(rows.get().status, stage)
        rows.update(status="awaiting_approval")
        quote.status = "rejected"
        sync_quotation_work(quote)
        self.assertEqual(rows.get().status, "quotation")
        m.ServiceJob.objects.filter(pk=quote.job_equipment.job_id).update(status="closed")
        quote.status = "approved"
        sync_quotation_work(quote)
        self.assertEqual(rows.get().status, "quotation")

    def test_handoff_maintenance_and_repair_same_dispatcher(self):
        self.inbox_fixture()
        old = self.handoff_assign(self.t1, "repair")["id"]
        self.handoff_answer(old, self.t1)
        ids = []
        for days, purpose in enumerate(("maintenance", "repair"), 1):
            start = timezone.now() + timedelta(days=days)
            ids.append(m.ServiceAppointment.objects.create(
                assignment_id=old, job_equipment=self.assignment.job_equipment, technician=self.t1,
                purpose=purpose, status="confirmed", scheduled_start=start,
                scheduled_end=start + timedelta(hours=1),
            ).pk)
        self.browser.force_login(self.manager.user)
        page = self.browser.get(reverse("portal-workflow", args=["assign", self.assignment.job_equipment_id]))
        self.assertContains(page, 'data-visit-purpose="repair"', count=2)
        new = self.handoff_assign(self.t2, "repair")["id"]
        self.handoff_answer(new, self.t2)
        notes = self.manager.user.notifications.filter(event_key__startswith="staff:v2:handoff:")
        self.assertCountEqual(notes.values_list("appointment_id", flat=True), ids)
        m.ServiceAppointment.objects.filter(pk=ids[0]).update(status="cancelled")
        # The header also includes the bell preview. Count only table actions.
        page = self.browser.get(self.inbox)
        self.assertContains(page, 'value="open">Update appointment</button>', count=1)
        self.assertContains(page, 'value="open">View appointment</button>', count=1)

    def rental_request(self, *items):
        data = {"items": [{"id": item.code, "quantity": qty} for item, qty in items]}
        return self.post(C + "rentals/", data, 201)["order_id"]

    def test_rental_stock_two_customers_and_duplicate_review(self):
        item = m.RentalItem.objects.create(region=self.r, name="Generator", code="gen", available=5)
        first = self.rental_request((item, 4))
        second_owner, _, _ = self.company("second-renter", self.r)
        self.client.force_authenticate(second_owner)
        second = self.rental_request((item, 4))
        item.refresh_from_db()
        self.assertEqual(item.available, 5)
        self.client.force_authenticate(self.staff)
        self.post(S + f"rentals/{first}/review/", {"status": "confirmed"})
        self.post(S + f"rentals/{first}/review/", {"status": "confirmed"}, 400)
        err = self.post(S + f"rentals/{second}/review/", {"status": "confirmed"}, 400)
        self.assertIn("Requested 4, available 1", err["message"])
        self.assertEqual(m.RentalOrder.objects.get(pk=second).status, "processing")
        self.assertFalse(second_owner.notifications.filter(event_type="rental_decision").exists())
        self.post(S + f"rentals/{second}/review/", {"status": "rejected", "reason": "No stock"})
        self.client.force_authenticate(second_owner)
        self.assertEqual(self.client.get(C + "rentals/").data["items"][0]["available"], 1)
        event = m.AuditEvent.objects.get(action="rental.confirmed", record_id=str(first))
        self.assertEqual(event.changes["stock"], [
            {"item_id": item.pk, "before": 5, "quantity": 4, "after": 1}
        ])

    def test_rental_stock_admin_multi_item_recheck(self):
        self.inbox_fixture()
        a = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=3)
        b = m.RentalItem.objects.create(region=self.r, name="Lift", code="lift", available=2)
        pk = self.rental_request((a, 2), (b, 2))
        url = reverse("portal-workflow", args=["rental-review", pk])
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(url), "Available now")
        m.RentalItem.objects.filter(pk=b.pk).update(available=1)
        data = {"status": "confirmed", "reason": "",
                **{f"confirmed_{line.pk}": "2" for line in m.RentalOrderLine.objects.filter(order_id=pk)}}
        self.assertContains(self.browser.post(url, data), "Requested 2, available 1")
        a.refresh_from_db()
        self.assertEqual(a.available, 3)
        m.RentalItem.objects.filter(pk=b.pk).update(available=2, is_active=False)
        self.assertContains(self.browser.post(url, data), "Lift is inactive")
        m.RentalItem.objects.filter(pk=b.pk).update(is_active=True)
        self.assertEqual(self.browser.post(url, data).status_code, 302)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.available, b.available), (1, 0))

    def test_rental_adjustment_and_independent_partial_returns(self):
        self.inbox_fixture()
        a = m.RentalItem.objects.create(region=self.r, name="Generator", code="gen", available=3)
        b = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=2)
        pk = self.rental_request((a, 3), (b, 2))
        order = m.RentalOrder.objects.get(pk=pk)
        first, second = order.items.order_by("item_id")
        m.RentalItem.objects.filter(pk=a.pk).update(available=2)
        url = reverse("portal-workflow", args=["rental-review", pk])
        self.browser.force_login(self.manager.user)
        self.assertContains(self.browser.get(url), f'confirmed_{first.pk}')
        payload = {"status": "confirmed", "reason": "",
                   f"confirmed_{first.pk}": 2, f"confirmed_{second.pk}": 2}
        self.assertEqual(self.browser.post(url, payload).status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((first.quantity, first.confirmed_quantity, second.confirmed_quantity), (3, 2, 2))
        self.assertEqual((a.available, b.available), (0, 0))
        return_url = C + f"rentals/{pk}/return/"
        self.client.force_authenticate(self.owner)
        self.post(return_url, {"line_id": first.pk, "quantity": 3}, 400)
        self.post(return_url, {"line_id": first.pk, "quantity": 1}, 201)
        self.post(return_url, {"line_id": first.pk, "quantity": 1}, 400)
        self.post(return_url, {"line_id": second.pk, "quantity": 2}, 201)
        a.refresh_from_db()
        self.assertEqual(a.available, 0)
        review_url = reverse("portal-workflow", args=["rental-return", pk])
        self.assertContains(self.browser.get(review_url), "Pending return")
        first_return = first.returns.get()
        second_return = second.returns.get()
        for row in (first_return, second_return):
            self.assertEqual(self.browser.post(review_url, {"return_id": row.pk, "status": "confirmed"}).status_code, 302)
        a.refresh_from_db()
        b.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((a.available, b.available, order.status), (1, 2, "confirmed"))
        self.post(return_url, {"line_id": first.pk, "quantity": 1}, 201)
        final_return = first.returns.get(status="pending")
        self.assertEqual(self.browser.post(review_url, {"return_id": final_return.pk, "status": "confirmed"}).status_code, 302)
        order.refresh_from_db()
        self.assertEqual(order.status, "completed")
        self.assertIsNotNone(order.completed_at)
        self.assertEqual(self.browser.post(review_url, {"return_id": final_return.pk, "status": "confirmed"}).status_code, 403)
        a.refresh_from_db()
        self.assertEqual(a.available, 2)
        self.client.force_authenticate(self.other)
        self.post(return_url, {"line_id": first.pk, "quantity": 1}, 404)

    def test_rental_zero_line_and_declined_return_do_not_change_stock(self):
        a = m.RentalItem.objects.create(region=self.r, name="Generator", code="gen", available=2)
        b = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=2)
        pk = self.rental_request((a, 2), (b, 2))
        one, two = m.RentalOrderLine.objects.filter(order_id=pk).order_by("item_id")
        self.client.force_authenticate(self.staff)
        path = S + f"rentals/{pk}/review/"
        self.post(path, {"status": "confirmed", "confirmed_quantities": {str(one.pk): 0, str(two.pk): 0}}, 400)
        self.post(path, {"status": "confirmed", "confirmed_quantities": {str(one.pk): 3, str(two.pk): 0}}, 400)
        self.post(path, {"status": "confirmed", "confirmed_quantities": {str(one.pk): 1, str(two.pk): 0}})
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.available, b.available), (1, 2))
        self.client.force_authenticate(self.owner)
        return_url = C + f"rentals/{pk}/return/"
        self.post(return_url, {"line_id": two.pk, "quantity": 1}, 400)
        self.post(return_url, {"line_id": one.pk, "quantity": 1}, 201)
        row = one.returns.get()
        browser = Client()
        browser.force_login(self.staff)
        review_url = reverse("portal-workflow", args=["rental-return", pk])
        self.assertEqual(browser.post(review_url, {"return_id": row.pk, "status": "rejected",
                                                   "reason": "Not yet received"}).status_code, 302)
        a.refresh_from_db()
        one.refresh_from_db()
        self.assertEqual((a.available, one.returned_quantity), (1, 0))
        page = browser.get(reverse("admin:web_rentalorder_change", args=[pk]))
        self.assertContains(page, "Rental items and return history")
        self.assertContains(page, "Not yet received")
        self.post(return_url, {"line_id": one.pk, "quantity": 1}, 201)

    def test_rental_images_are_region_scoped(self):
        item = m.RentalItem.objects.create(region=self.r, code="img", name="Image",
                                           available=0, image=image())
        rows = self.client.get(C + "rentals/").data["items"]
        self.assertEqual(rows[0]["image_id"], item.pk)
        url = C + f"rentals/images/{item.pk}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG\r\n\x1a\n"))
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_rental_stock_stale_catalog_form_and_manual_restock(self):
        item = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill",
                                           category="Tools", available=5)
        pk = self.rental_request((item, 4))
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("admin:web_rentalitem_change", args=[item.pk])
        self.assertContains(browser.get(url), 'name="original_available" value="5"')
        self.client.force_authenticate(self.staff)
        self.post(S + f"rentals/{pk}/review/", {"status": "confirmed"})
        data = {"name": "Drill", "category": "Tools", "available": 5,
                "original_available": 5, "is_active": "on"}
        self.assertContains(browser.post(url, data), "Rental stock changed")
        item.refresh_from_db()
        self.assertEqual(item.available, 1)
        data["original_available"] = 1
        self.assertEqual(browser.post(url, data).status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.available, 5)

    def test_rental_stock_rollback_on_notification_error(self):
        item = m.RentalItem.objects.create(region=self.r, name="Drill", code="drill", available=3)
        pk = self.rental_request((item, 2))
        from customer.rentals import record_outcome
        with patch("customer.rentals.notify", side_effect=RuntimeError("test failure")):
            with self.assertRaises(RuntimeError):
                record_outcome(self.staff, pk, "confirmed", "")
        item.refresh_from_db()
        self.assertEqual(item.available, 3)
        self.assertEqual(m.RentalOrder.objects.get(pk=pk).status, "processing")
        self.assertFalse(m.AuditEvent.objects.filter(action="rental.confirmed").exists())

    def test_category_a_cancel_machine_and_parent_without_erasing_visits(self):
        machine, tech = self.machine_and_technician()
        job = machine.job
        other_equipment = m.Equipment.objects.create(
            company=self.co, current_site=self.site, equipment_type=self.e.equipment_type,
        )
        sibling = m.JobEquipment.objects.create(job=job, equipment=other_equipment, suffix="B")
        now = timezone.now()
        def visit(row, **kwargs):
            return m.ServiceAppointment.objects.create(
                job_equipment=row, purpose="repair", technician=tech,
                scheduled_start=now + timedelta(days=3), scheduled_end=now + timedelta(days=3, hours=1),
                status="confirmed", **kwargs,
            )
        upcoming = visit(machine)
        ongoing = visit(machine, actual_arrival=now)
        # Preserve a visit that took place even if the work has not been approved.
        visited = visit(machine, actual_arrival=now - timedelta(hours=2), actual_end=now-timedelta(hours=1))
        sibling_visit = visit(sibling)
        req = m.RescheduleRequest.objects.create(
            appointment=upcoming, requested_by=self.owner, original_start=upcoming.scheduled_start,
            original_end=upcoming.scheduled_end, appointment_version=upcoming.schedule_version,
            proposed_date=timezone.localdate() + timedelta(days=4), reason="Change shift",
        )
        browser = Client()
        browser.force_login(self.staff)
        machine_url = reverse("admin:web_jobequipment_change", args=[machine.pk])
        data = {"job": job.pk, "equipment": self.e.pk, "suffix": "A", "status": "cancelled"}
        self.assertContains(browser.post(machine_url, data), "Record departure before cancelling")
        job_url = reverse("admin:web_servicejob_change", args=[job.pk])
        job_data = {"company": self.co.pk, "site": self.site.pk, "region": self.r.pk,
                    "job_type": job.job_type, "description": job.description,
                    "status": "cancelled", "cancellation_reason": "Remaining work not needed"}
        self.assertContains(browser.post(job_url, job_data), "Record departure before cancelling")
        job.refresh_from_db()
        self.assertNotEqual(job.status, "cancelled")
        machine.refresh_from_db()
        upcoming.refresh_from_db()
        self.assertNotEqual(machine.status, "cancelled")
        self.assertEqual(upcoming.status, "confirmed")
        # Simulate the already-tested attendance workflow recording departure.
        m.ServiceAppointment.objects.filter(pk=ongoing.pk).update(actual_end=now + timedelta(minutes=1))
        page = browser.post(machine_url, data)
        self.assertEqual(page.status_code, 302, getattr(page.context and page.context["adminform"].form, "errors", ""))
        for row in (machine, upcoming, req, visited, sibling, sibling_visit):
            row.refresh_from_db()
        self.assertEqual(machine.status, "cancelled")
        self.assertEqual(upcoming.status, "cancelled")
        self.assertEqual(upcoming.schedule_version, 2)
        self.assertEqual(req.status, "rejected")
        self.assertIn("cancelled", req.decision_notes)
        self.assertEqual(req.reviewed_by, self.staff)
        self.assertEqual(visited.status, "confirmed")
        self.assertIsNotNone(visited.actual_end)
        self.assertEqual(sibling.status, "not_started")
        self.assertEqual(sibling_visit.status, "confirmed")
        self.assertTrue(m.Notification.objects.filter(
            recipient=self.owner, appointment=upcoming, event_type="visit_changed",
        ).exists())
        self.post(C + f"appointments/{upcoming.pk}/reschedule/",
                  {"date": str(req.proposed_date), "reason": "Try again"}, 400)
        # Cancelling the whole job now cancels the sibling's unstarted visit.
        completed_equipment = m.Equipment.objects.create(
            company=self.co, current_site=self.site, equipment_type=self.e.equipment_type,
        )
        completed = m.JobEquipment.objects.create(
            job=job, equipment=completed_equipment, suffix="C", status="completed", completed_at=now,
        )
        page = browser.post(job_url, job_data)
        self.assertEqual(page.status_code, 302, getattr(page.context and page.context["adminform"].form, "errors", ""))
        for row in (job, sibling, sibling_visit, visited, completed):
            row.refresh_from_db()
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(sibling.status, "cancelled")
        self.assertEqual(sibling_visit.status, "cancelled")
        self.assertEqual(completed.status, "completed")
        self.assertEqual(completed.completed_at, now)
        self.assertEqual(visited.status, "confirmed")
        self.assertEqual(m.ServiceAppointment.objects.filter(job_equipment__job=job).count(), 4)

    def test_category_a_reject_new_appointments_and_stale_reschedules(self):
        machine, _ = self.machine_and_technician()
        now = timezone.now()
        visit = m.ServiceAppointment.objects.create(
            job_equipment=machine, purpose="repair", status="confirmed",
            scheduled_start=now + timedelta(days=2), scheduled_end=now + timedelta(days=2, hours=1),
        )
        req = m.RescheduleRequest.objects.create(
            appointment=visit, requested_by=self.owner, original_start=visit.scheduled_start,
            original_end=visit.scheduled_end, appointment_version=1,
            proposed_date=timezone.localdate()+timedelta(days=3), reason="Change shift",
            status="alternative", alternative_date=timezone.localdate()+timedelta(days=4),
        )
        # Reproduce a legacy inconsistency without running the new cancellation workflow.
        m.ServiceJob.objects.filter(pk=machine.job_id).update(status="cancelled")
        with self.assertRaises(ValidationError):
            m.ServiceAppointment(
                job_equipment=m.JobEquipment.objects.get(pk=machine.pk), purpose="repair",
                scheduled_start=now+timedelta(days=5), scheduled_end=now+timedelta(days=5,hours=1),
            ).full_clean()
        browser = Client()
        browser.force_login(self.staff)
        field = browser.get(reverse("admin:web_serviceappointment_add")).context["adminform"].form.fields["job_equipment"]
        self.assertNotIn(machine, field.queryset)
        self.assertIn(machine, browser.get(reverse(
            "admin:web_serviceappointment_change", args=[visit.pk],
        )).context["adminform"].form.fields["job_equipment"].queryset)
        payload = self.client.get(C + "maintenance/").data
        self.assertFalse(next(v for v in payload["appointments"] if v["id"] == visit.pk)["can_reschedule"])
        self.assertFalse(next(r for r in payload["reschedule_requests"] if r["id"] == req.pk)["can_accept_alternative"])
        self.post(C + f"reschedules/{req.pk}/respond/", {"action": "accept_alternative"}, 400)
        self.client.force_authenticate(self.staff)
        self.post(S + f"reschedules/{req.pk}/review/", {
            "action": "confirm", "start": (now+timedelta(days=4)).isoformat(),
            "end": (now+timedelta(days=4,hours=1)).isoformat(),
        }, 400)
        req.refresh_from_db()
        self.assertEqual(req.status, "alternative")
        # The normal staff UI must retain the ability to decline a legacy request,
        # without offering or accepting any scheduling operation.
        review = reverse("portal-workflow", args=["visit-review", req.pk])
        self.assertContains(browser.get(reverse("admin:web_reschedulerequest_changelist")), review)
        self.assertEqual(
            list(browser.get(review).context["form"].fields["action"].choices),
            [("reject", "Decline")],
        )
        original_window = (visit.scheduled_start, visit.scheduled_end, visit.schedule_version)
        for action in ("confirm", "alternative"):
            response = browser.post(review, {
                "action": action, "date": str(timezone.localdate()+timedelta(days=4)),
                "start": (now+timedelta(days=4)).isoformat(),
                "end": (now+timedelta(days=4,hours=1)).isoformat(),
            })
            self.assertIn("action", response.context["form"].errors)
            req.refresh_from_db()
            self.assertEqual(req.status, "alternative")
        self.assertEqual(browser.post(review, {"action": "reject"}).status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, "rejected")
        visit.refresh_from_db()
        self.assertEqual((visit.scheduled_start, visit.scheduled_end, visit.schedule_version), original_window)
        self.assertNotContains(browser.get(reverse("admin:web_reschedulerequest_changelist")), review)

    def test_category_a_amc_due_dates_only_for_covered_maintenance(self):
        machine, _ = self.machine_and_technician()
        now = timezone.now()
        today = timezone.localdate()
        contract = m.AMCContract.objects.create(
            company=self.co, contract_number="TEST-A", start_date=today, end_date=today+timedelta(days=365),
            status="active", service_interval_months=3,
        )
        machine.amc_coverage = m.AMCEquipmentCoverage.objects.create(
            equipment=self.e, contract=contract, internal_reference="A", start_date=today,
            end_date=contract.end_date,
        )
        machine.save(update_fields=["amc_coverage"])
        visits = {}
        for purpose in ("inspection", "repair", "maintenance"):
            visits[purpose] = m.ServiceAppointment.objects.create(
                job_equipment=machine, purpose=purpose, original_due_date=today,
                scheduled_start=now+timedelta(days=3), scheduled_end=now+timedelta(days=4),
            )
        rows = {row["id"]: row for row in self.client.get(C+"maintenance/").data["appointments"]}
        for purpose, visit in visits.items():
            row = rows[visit.pk]
            self.assertEqual(row["timezone"], self.r.timezone)
            self.assertEqual(row["amc_due_date"], today if purpose=="maintenance" else None)
            self.assertTrue(row["is_amc"])

    def test_category_a_completion_previous_version_choices(self):
        machine, tech = self.machine_and_technician()
        other = m.JobEquipment.objects.create(job=self.job(), equipment=self.e, suffix="B")
        first = m.JobCompletionCard.objects.create(
            job_equipment=machine, technician=tech, completed_at=timezone.now(),
        )
        unrelated = m.JobCompletionCard.objects.create(
            job_equipment=other, technician=tech, completed_at=timezone.now(),
        )
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("admin:web_jobcompletioncard_add")
        for version, expected in ((1, []), (2, [first]), ("bad", [])):
            field = browser.get(url, {"choice_job_equipment": machine.pk, "choice_version": version}).context["adminform"].form.fields["previous_version"]
            self.assertEqual(list(field.queryset), expected)
            self.assertNotIn(unrelated, field.queryset)

    def test_category_a_quotation_documents_keep_versions_not_duplicate_snapshots(self):
        from customer.records import jobs_for
        from web.staff_forms import task_available

        report = self.report()
        first = self.quote(report)
        first.status = "rejected"
        first.decided_at = timezone.now()
        first.total = first.subtotal = Decimal("100")
        first.save()
        second = m.Quotation.objects.create(
            job_equipment=first.job_equipment, inspection_report=report,
            region=self.r, currency="SAR", number=first.number, version=2,
            previous_version=first, status="approved", sent_at=first.sent_at,
            expires_at=first.expires_at, decided_at=timezone.now(),
            total=Decimal("150"), subtotal=Decimal("150"),
        )
        template = m.DocumentTemplate.objects.filter(document_type="quotation", is_active=True).first()
        docs = []
        for source, state in ((first,"sent"), (first,"rejected"), (second,"sent"), (second,"approved")):
            docs.append(m.GeneratedDocument.objects.create(
                quotation=source, template=template, document_number=source.number,
                visibility="customer", status="ready", published_at=timezone.now(),
                file="synthetic.pdf", data_snapshot={"source_status": state},
            ))
        jobs = jobs_for(self.co)
        links = jobs[0]["machines"][0]["documents"]
        self.assertEqual([(d["id"],d["version"],d["status"]) for d in links],
                         [(docs[1].pk,1,"rejected"),(docs[3].pk,2,"approved")])
        self.assertEqual(m.GeneratedDocument.objects.filter(quotation__in=[first,second]).count(),4)
        from customer.documents import archive
        # Repeated publications should not inflate the history count. A later
        # stale sent snapshot must not displace the approved decision PDF.
        m.GeneratedDocument.objects.create(
            quotation=second, template=template, document_number=second.number,
            visibility="customer", status="ready", published_at=timezone.now(),
            file="stale.pdf", data_snapshot={"source_status": "sent"},
        )
        library = [row for row in archive(self.co) if row["type"] == "quotation"]
        self.assertEqual({(row["id"], row["previous_version"], row["source_status"]) for row in library},
                         {(f"pdf-{docs[1].pk}", True, "rejected"),
                          (f"pdf-{docs[3].pk}", False, "approved")})
        self.assertEqual(m.GeneratedDocument.objects.filter(quotation__in=[first,second]).count(),5)
        rows = {q["id"]: q for q in self.client.get(C+"maintenance/").data["quotations"]}
        self.assertFalse(rows[first.pk]["is_current"])
        self.assertTrue(rows[second.pk]["is_current"])
        self.assertFalse(task_available(self.staff,"quotation-publish",first))
        browser = Client()
        browser.force_login(self.staff)
        url = reverse("admin:web_quotation_changelist")
        self.assertEqual([q.pk for q in browser.get(url).context["cl"].result_list], [second.pk])
        self.assertEqual({q.pk for q in browser.get(url, {"versions":"all"}).context["cl"].result_list},
                         {first.pk,second.pk})
        history = browser.get(url, {"versions": "all", "job_equipment__id__exact": first.job_equipment_id})
        self.assertEqual({q.pk for q in history.context["cl"].result_list}, {first.pk, second.pk})
        page = browser.get(reverse("admin:web_quotation_change", args=[first.pk]))
        self.assertContains(page, "Open v2")
        self.assertContains(page, "View history")
        self.assertNotContains(page, reverse("portal-workflow", args=["quotation-publish", first.pk]))

    def test_admin_usability_assignment_labels_preserve_visit_purpose(self):
        self.inbox_fixture()
        machine = self.assignment.job_equipment
        browser = self.browser
        browser.force_login(self.manager.user)
        url = reverse("admin:web_jobequipment_changelist")
        base = reverse("portal-workflow", args=["assign", machine.pk])
        inspection = reverse("portal-workflow", args=["assign", machine.pk], query={"purpose": "inspection"})
        repair = reverse("portal-workflow", args=["assign", machine.pk], query={"purpose": "repair"})

        def assert_links(inspection_label, repair_label):
            page = browser.get(url)
            self.assert_admin_link(page, f"{inspection}", f"{inspection_label} (Inspection)")
            self.assert_admin_link(page, f"{repair}", f"{repair_label} (Repair / maintenance)")

        assert_links("Reassign technician", "Assign technician")
        self.assertEqual(browser.get(inspection).context["form"].initial["purpose"], "inspection")
        self.assertEqual(browser.get(repair).context["form"].initial["purpose"], "repair")
        self.assignment.status = "accepted"
        self.assignment.responded_at = timezone.now()
        self.assignment.save(update_fields=["status", "responded_at"])
        assert_links("Reassign technician", "Assign technician")

        self.assignment.status = "declined"
        self.assignment.decline_reason = "Unavailable"
        self.assignment.ended_at = timezone.now()
        self.assignment.save(update_fields=["status", "decline_reason", "ended_at"])
        assert_links("Assign another technician", "Assign technician")

        self.assignment.status = "completed"
        self.assignment.save(update_fields=["status"])
        self.assert_admin_link(browser.get(url), f"{base}", f"Assign technician")
        # Finished inspection must not block a first repair assignment.
        m.JobAssignment.objects.create(
            job_equipment=machine, purpose="repair", technician=self.t2, assigned_by=self.manager.user,
        )
        assert_links("Assign technician", "Reassign technician")
        self.assertEqual(machine.assignments.count(), 2)

        machine.status = "cancelled"
        machine.save(update_fields=["status"])
        self.assertNotContains(browser.get(url), base)
        browser.force_login(self.remote.user)
        self.assertFalse(browser.get(url).context["cl"].result_list)
        machine.assigned_technician = self.t1
        machine.status = "not_started"
        machine.save(update_fields=["assigned_technician", "status"])
        browser.force_login(self.t1.user)
        self.assertNotContains(browser.get(url), base)

    def test_admin_usability_job_context_and_scoped_visit_dates(self):
        from django.contrib.admin.utils import lookup_field

        self.inbox_fixture()
        machine = self.assignment.job_equipment
        job = machine.job
        now = timezone.now()
        job.job_type = "amc"
        job.status = "open"
        job.requested_date = now.date() + timedelta(days=1)
        job.save(update_fields=["job_type", "status", "requested_date"])
        contract = m.AMCContract.objects.create(
            company=self.co, contract_number="ADM-AMC-1",
            start_date=now.date(), end_date=now.date() + timedelta(days=90), status="active",
        )
        coverage = m.AMCEquipmentCoverage.objects.create(
            contract=contract, equipment=self.e, internal_reference="ADM-COVER-1",
            start_date=contract.start_date, end_date=contract.end_date,
        )
        machine.amc_coverage = coverage
        machine.assigned_technician = self.t1
        machine.save(update_fields=["amc_coverage", "assigned_technician"])
        empty = self.job()
        empty_machine = m.JobEquipment.objects.create(job=empty, equipment=self.e, suffix="A")
        m.ServiceAppointment.objects.create(
            job_equipment=machine, purpose="inspection", status="cancelled",
            scheduled_start=now, scheduled_end=now + timedelta(hours=1),
        )
        scheduled = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=self.t1, assignment=self.assignment,
            purpose="inspection", status="confirmed",
            scheduled_start=now + timedelta(days=2), scheduled_end=now + timedelta(days=2, hours=1),
            original_due_date=job.requested_date,
        )
        maintenance = m.ServiceAppointment.objects.create(
            job_equipment=machine, technician=self.t1, purpose="maintenance", status="planned",
            scheduled_start=now + timedelta(days=3), scheduled_end=now + timedelta(days=4),
            original_due_date=job.requested_date,
        )
        browser = self.browser
        browser.force_login(self.manager.user)

        def values(model, row):
            page = browser.get(reverse(f"admin:web_{model}_changelist"))
            self.assertEqual(page.status_code, 200)
            self.assertContains(page, self.site.name)
            cl = page.context["cl"]
            record = next(item for item in cl.result_list if item.pk == row.pk)
            return {
                getattr(field, "__name__", field): lookup_field(field, record, cl.model_admin)[2]
                for field in cl.list_display if field != "action_checkbox"
            }

        for model, row in (("servicejob", job), ("jobequipment", machine), ("jobassignment", self.assignment)):
            fields = values(model, row)
            self.assertIn("AMC", str(fields["job_type"]).upper())
            self.assertIn(contract.contract_number, fields["amc_reference"])
            self.assertEqual(fields["requested_date"], job.requested_date)
            self.assertEqual(fields["first_open_visit"], scheduled.scheduled_start)

        for model, row in (("servicejob", empty), ("jobequipment", empty_machine)):
            fields = values(model, row)
            self.assertIsNone(fields["amc_reference"])
            self.assertIsNone(fields["first_open_visit"])

        fields = values("serviceappointment", maintenance)
        self.assertEqual(fields["scheduled_end"], maintenance.scheduled_end)
        self.assertEqual(fields["original_amc_due_date"], job.requested_date)
        self.assertIsNone(values("serviceappointment", scheduled)["original_amc_due_date"])

        browser.force_login(self.t1.user)
        for model in ("servicejob", "jobequipment", "jobassignment", "serviceappointment"):
            page = browser.get(reverse(f"admin:web_{model}_changelist"))
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, contract.contract_number)
            self.assertNotContains(page, "column-amc_reference")

    def test_admin_usability_site_search_and_equipment_site(self):
        self.inbox_fixture()
        self.site.name = "North Warehouse"
        self.site.address = "Industrial Road 24"
        self.site.save(update_fields=["name", "address"])
        self.site2.name = "North Warehouse"
        self.site2.address = self.site.address
        self.site2.save(update_fields=["name", "address"])
        browser = self.browser
        browser.force_login(self.manager.user)
        url = reverse("admin:web_customersite_changelist")
        for term in ("North Warehouse", self.co.name, "Industrial Road 24", self.r.name, self.r.code):
            page = browser.get(url, {"q": term})
            self.assertEqual(page.status_code, 200)
            self.assertEqual(list(page.context["cl"].result_list), [self.site])
        page = browser.get(reverse("admin:web_equipment_changelist"))
        self.assertContains(page, "Current site")
        self.assert_admin_cell(page, "site_name", "North Warehouse")

    def test_admin_usability_invoice_formatting_due_date_and_line_precision(self):
        from django.contrib.admin.utils import lookup_field
        from zoneinfo import ZoneInfo

        now = timezone.now()
        today = timezone.localdate(now, timezone=ZoneInfo(self.r.timezone))
        invoice = m.Invoice.objects.create(
            company=self.co, region=self.r, job=self.job(), currency="SAR",
            status="issued", number="ADMIN-INV", issued_at=now,
            subtotal=Decimal("1234.50"), total=Decimal("1234.50"),
            issue_date=today - timedelta(days=2), due_date=today - timedelta(days=1),
        )
        m.Payment.objects.create(
            invoice=invoice, amount=Decimal("100"), paid_at=now, method="cash",
        )
        m.CreditNote.objects.create(
            invoice=invoice, number="ADMIN-CREDIT", amount=Decimal("10"), reason="Adjustment",
            created_by=self.staff,
        )
        draft = m.Invoice.objects.create(
            company=self.co, region=self.r, job=self.job(), currency="SAR",
            status="draft", issue_date=invoice.issue_date, due_date=invoice.due_date,
        )
        for quantity in ("100.000", "1.250", "0.125"):
            m.InvoiceLine.objects.create(
                invoice=draft, category="part", description=f"Part {quantity}",
                quantity=Decimal(quantity), unit_price=Decimal("1234.50"),
                line_total=m.calculate_line_total(Decimal(quantity), Decimal("1234.50")),
            )
        browser = Client()
        browser.force_login(self.staff)
        page = browser.get(reverse("admin:web_invoice_changelist"))
        self.assertContains(page, "Due date")
        self.assert_admin_cell(page, "total", "1,234.50")
        self.assertContains(page, "<strong>Overdue</strong>", html=True, count=1)
        cl = page.context["cl"]
        rows = {row.pk: row for row in cl.result_list}
        self.assertTrue(rows[invoice.pk]._ledger_overdue)
        self.assertIn("Overdue", cl.model_admin.due_date_display(rows[invoice.pk]))
        self.assertFalse(rows[draft.pk]._ledger_overdue)
        self.assertNotIn("Overdue", cl.model_admin.due_date_display(rows[draft.pk]))
        self.assertEqual(cl.model_admin.pending_amount(rows[invoice.pk]), "1,124.50")
        self.assertIsNone(cl.model_admin.pending_amount(rows[draft.pk]))

        page = browser.get(reverse("admin:web_invoiceline_changelist"))
        self.assertContains(page, "Unit price")
        cl = page.context["cl"]
        columns = {getattr(field, "__name__", field): field for field in cl.list_display}
        quantities = set()
        for row in cl.result_list:
            get = lambda name: lookup_field(columns[name], row, cl.model_admin)[2]
            quantities.add(get("quantity"))
            self.assertEqual(get("unit_price"), "1,234.50 SAR")
            self.assertEqual(get("line_total"), f"{row.line_total:,.2f} SAR")
        self.assertEqual(quantities, {"100", "1.25", "0.125"})
