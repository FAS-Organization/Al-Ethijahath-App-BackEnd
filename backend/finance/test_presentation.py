from decimal import Decimal as D
from io import BytesIO

from django.test import SimpleTestCase
from openpyxl import load_workbook
from pypdf import PdfReader

from .dashboard import dashboard
from .exports import export
from .presentation import VAT, vat_rows


class PresentationTests(SimpleTestCase):
    def sample(self):
        return {
            "title": "Demo · SAR",
            "summary": [["Recognized revenue", "2400.00"], ["Net profit", "346.00"]],
            "warnings": ["Check payroll"],
            "tables": [
                [VAT, ["Metric", "Value"], vat_rows(D("375"), [(150, D("15"))])],
                ["Entry history", ["Date", "Reference", "Details"], [
                    ["2026-12-01", "INV", "{'invoice_number': 'ABC', 'items': [1, 2]}"],
                    ["2026-12-02", "PAY", {"source": "=1+2"}],
                ]],
            ],
        }

    def test_unverified_and_cross_period_credits(self):
        self.assertEqual(dict(vat_rows(100, [(150, None)]))["Adjusted VAT"], "Pending review")
        self.assertEqual(dict(vat_rows(100, [(0, None)]))["Adjusted VAT"], 100)
        self.assertEqual(dict(vat_rows(0, [(150, D("15"))]))["Adjusted VAT"], -15)
        self.assertEqual(dict(vat_rows(100, [(150, D("0"))]))["Adjusted VAT"], 100)

    def test_summary_and_full_pdf(self):
        for fmt in ("summary", "pdf"):
            result = export(self.sample(), fmt)
            self.assertEqual(result["Cache-Control"], "private, no-store")
            self.assertEqual(result["Content-Type"], "application/pdf")
            doc = PdfReader(BytesIO(result.content))
            text = " ".join(p.extract_text() for p in doc.pages)
            for label in ("Check payroll", "346.00", "360.00"):
                self.assertIn(label, text)
            self.assertNotIn("{'invoice_number'", text)
            if fmt == "summary":
                self.assertEqual(len(doc.pages), 1)
                self.assertNotIn("Entry history", text)
            else:
                self.assertIn("Invoice number", text)

    def test_excel_keeps_one_row_per_entry_and_safe_detail_values(self):
        book = load_workbook(BytesIO(export(self.sample(), "xlsx").content))
        self.assertEqual(book.active["B5"].value, 346)
        self.assertEqual(book[VAT]["B7"].value, 360)
        self.assertEqual(book["Entry history"].max_row, 5)
        self.assertEqual(book["Entry details"]["C4"].value, "Invoice number")
        self.assertEqual(book["Entry details"]["D7"].value, "=1+2")
        self.assertEqual(book["Entry details"]["D7"].data_type, "s")

    def test_saved_report_without_vat_never_invents_a_split(self):
        data = self.sample()
        data["tables"].pop(0)
        view = dashboard(data)
        self.assertFalse(view["vat"])
        self.assertIn("Invoice number: ABC", view["details"][0][2][0][-1])
        self.assertTrue(data["tables"][0][2][0][-1].startswith("{"))
