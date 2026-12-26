"""Standalone smoke tests, also discovered by manage.py test web."""
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as Record
from unittest import TestCase, skipUnless
from unittest.mock import patch

from PIL import features
from customer.pdf_templates.renderer import ASSETS, render


def example():
    return dict(customer="Sahara Ridge Logistics LLC", number="RYD-000184",
                address="Warehouse 04, Industrial City, Riyadh", reference="1042A",
                equipment="Forklift · Toyota 8FD30 · FL-017", status="Sent",
                version=1, currency="SAR", date=date(2026, 12, 3), due=date(2026, 12, 22),
                expires=datetime(2026, 12, 17, 12, tzinfo=timezone.utc),
                summary="Replace seals & hoses <inspection 1042A>.", estimate="2 working days",
                terms="Additional work requires approval.", subtotal=Decimal("2200.00"),
                discount=0, tax=330, total=2530, balances={"SAR": 800, "AED": 500})


ITEMS = [["Description", "Quantity", "Unit price", "Line total"],
         ["Lift cylinder seal kit", "1", "680", "680"],
         ["Hydraulic hose assembly", "1", "420", "420"],
         ["Hydraulic oil", "10", "28", "280"],
         ["Repair labour", "4", "150", "600"],
         ["Load test and leak check", "1", "220", "220"]]


class BrandedPDFTests(TestCase):
    def check_pdf(self, kind, rows, context=None, signatures=()):
        result = render(kind, context or example(), rows, signatures)
        self.assertTrue(result.startswith(b"%PDF-"))
        self.assertTrue(result.rstrip().endswith(b"%%EOF"))
        return result

    def test_all_kinds(self):
        for kind in ("quotation", "invoice"):
            self.check_pdf(kind, ITEMS)
        for kind in ("inspection", "completion", "amc"):
            self.check_pdf(kind, [["A", "B", "C", "D"], ["x", "y", "z", "1"]])
        self.check_pdf("statement", [["Date", "Invoice", "Entry", "Currency", "Amount"],
                                     ["2026-12-14", "INV-1", "Payment", "SAR", "-100"]])

    def test_long_content(self):
        rows = ITEMS[:1] + ITEMS[1:] * 20 + [["Long description " * 400, 1, 0, 0]]
        result = self.check_pdf("invoice", rows)
        self.assertGreater(result.count(b"/Type /Page\n"), 1)

    def test_empty_summary_and_missing_logo(self):
        with patch.object(Path, "is_file", return_value=False):
            self.check_pdf("amc", [["Date", "Site", "Equipment", "Reference"]],
                           {"customer": "Example", "number": "AMC-1", "period": "June 2026"})

    def test_two_signature_images(self):
        field = ASSETS / "logo.png"
        self.check_pdf("inspection", [], example() | {"status": "Approved"},
                       [("Technician: Example", field), ("Customer: Example", field)])

    @skipUnless(features.check("raqm"), "Arabic shaping requires libraqm")
    def test_arabic_and_escaping(self):
        self.check_pdf("quotation", ITEMS, example() | {
            "customer": "شركة المعدات الحديثة", "terms": "صيانة المعدات 1042",
        })

    def test_unavailable_payment_image(self):
        with self.assertLogs("customer.pdf_templates.renderer", level="WARNING"):
            self.check_pdf("invoice", ITEMS, example() | {"qr": ASSETS / "missing.png"})

    def test_invoice_projection_excludes_internal_data(self):
        from customer.pdf_templates.context import publication_data
        region = Record(timezone="Asia/Riyadh", payment_qr=None, bank_details="Bank")
        source = Record(currency="SAR", subtotal=100, discount=1, tax_amount=3, total=102,
                        issue_date=date.today(), due_date=date.today(), status="issued",
                        internal_notes="Private", get_status_display=lambda: "Issued")
        data = publication_data("invoice", source, Record(pk=1, region=region), None,
                                "INV-12", Record(fixed_content={}), "Customer", "Address")
        self.assertEqual(data["total"], 102)
        self.assertNotIn("internal_notes", data)
        self.check_pdf("invoice", ITEMS[:1], data)

    def equipment_context(self, kind, snapshot, equipment):
        from customer.pdf_templates.context import publication_data

        source = Record(
            get_status_display=lambda: "Pending approval", version=1,
            finalized_at=None, submitted_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
            remarks="Inspection notes", work_summary="Work performed",
            final_condition="Operational", out_of_scope_notes="",
            currency="SAR", subtotal=100, discount=0, tax_amount=15, total=115,
            customer_summary="Replace hose", estimated_completion_text="2 days",
            terms="", sent_at=datetime(2026, 12, 3, tzinfo=timezone.utc), expires_at=None,
        )
        machine = Record(reference="25A", equipment_snapshot=snapshot,
                         equipment=equipment, reported_issue="Hydraulic leak")
        return publication_data(
            kind, source, Record(pk=25, region=Record(timezone="Asia/Riyadh")),
            machine, "DEMO-25A", Record(fixed_content={}), "Customer", "Warehouse",
        )

    def test_admin_created_equipment_without_snapshot(self):
        equipment = Record(equipment_type=Record(name="Forklift"), brand="Toyota",
                           model_name="8FD25", customer_asset_number="FL-001",
                           serial_number="SER-123")
        for kind in ("inspection", "quotation", "completion"):
            with self.subTest(kind=kind):
                data = self.equipment_context(kind, {}, equipment)
                self.assertEqual(data["equipment"], "Forklift · Toyota · 8FD25 · FL-001 · S/N: SER-123")
                self.check_pdf(kind, ITEMS if kind == "quotation" else [], data)

    def test_complete_snapshot_remains_authoritative(self):
        snapshot = dict(equipment_type="Crane", brand="Original brand", model_name="Original model",
                        customer_asset_number="OLD-001", serial_number="OLD-SERIAL")
        # A complete snapshot should not need the current equipment record.
        data = self.equipment_context("inspection", snapshot, None)
        self.assertEqual(data["equipment"],
                         "Crane · Original brand · Original model · OLD-001 · S/N: OLD-SERIAL")

    def test_partial_snapshot_fills_missing_keys_without_overwriting_saved_values(self):
        equipment = Record(equipment_type=Record(name="Forklift"), brand="Toyota",
                           model_name="8FD25", customer_asset_number="FL-001",
                           serial_number="SER-123")
        snapshot = {"equipment_type": "Crane", "brand": "Old brand", "customer_asset_number": ""}
        data = self.equipment_context("completion", snapshot, equipment)
        self.assertEqual(data["equipment"], "Crane · Old brand · 8FD25 · S/N: SER-123")
        self.assertEqual(snapshot, {"equipment_type": "Crane", "brand": "Old brand", "customer_asset_number": ""})

    def test_optional_identifiers_are_not_invented(self):
        equipment = Record(equipment_type=Record(name="Forklift"), brand="", model_name="",
                           customer_asset_number="", serial_number="")
        data = self.equipment_context("inspection", {}, equipment)
        self.assertEqual(data["equipment"], "Forklift")
