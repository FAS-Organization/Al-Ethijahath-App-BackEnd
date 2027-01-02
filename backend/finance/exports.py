from io import BytesIO
from html import escape
from django.http import Http404, HttpResponse
from django.utils import timezone

from .dashboard import dashboard


def export(data, fmt, *, state="Provisional management report"):
    title = data["title"]
    note = (
        f"{state} · Generated {timezone.now():%Y-%m-%d %H:%M UTC}"
    )
    tables = [
        ("Profit and loss", ["Metric", "Value"], data["summary"]),
        ("Review", ["Check these items"], [[w] for w in data["warnings"]]),
        *data["tables"],
    ]
    if "Recognized revenue" in dict(data["summary"]):
        tables.insert(2, ("Costs by category", ["Account", "Category", "Amount"], dashboard(data)["costs"]))
    stream = BytesIO()
    if fmt == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from decimal import Decimal
        from openpyxl.utils import get_column_letter

        book = Workbook()
        book.remove(book.active)
        for name, head, rows in tables:
            sheet = book.create_sheet(name[:31])
            for row in ([title], [note], head, *rows):
                sheet.append(row)
                for cell in sheet[sheet.max_row]:
                    if cell.data_type == "f":
                        cell.data_type = "s"
                    if cell.row <= 3:
                        cell.font = Font(bold=True, color="921D29")
            for cell in sheet[3]:
                cell.fill = PatternFill("solid", fgColor="F9DFE0")
            for row in sheet.iter_rows(min_row=4):
                for cell in row:
                    if isinstance(cell.value, Decimal) and cell.value.as_tuple().exponent == -2:
                        cell.number_format = '#,##0.00;[Red](#,##0.00);0.00'
            if rows:
                sheet.auto_filter.ref = f"A3:{get_column_letter(len(head))}{sheet.max_row}"
            sheet.freeze_panes = "A4"
            for i in range(len(head)):
                sheet.column_dimensions[get_column_letter(i + 1)].width = 32
        book.save(stream)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif fmt == "pdf":
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.pagesizes import landscape, A4
        from reportlab.lib import colors

        styles = getSampleStyleSheet()
        doc = SimpleDocTemplate(
            stream,
            pagesize=landscape(A4),
            leftMargin=32,
            rightMargin=32,
            topMargin=45,
            bottomMargin=40,
        )

        def footer(c, d):
            c.setFillColor(colors.HexColor("#921D29"))
            c.drawString(35, 565, title)
            c.drawString(35, 20, note)
            c.drawRightString(800, 20, str(d.page))

        story = []
        for name, head, rows in tables:
            if not rows:
                continue
            story.append(Paragraph(escape(name), styles["Heading2"]))
            body = [
                [Paragraph(escape(str(v)), styles["BodyText"]) for v in row]
                for row in [head, *rows]
            ]
            story.extend(
                [
                    Table(
                        body,
                        colWidths=[758 / len(head)] * len(head),
                        repeatRows=1,
                        splitInRow=1,
                        style=[
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F9DFE0")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("LINEBELOW", (0, 0), (-1, -1), 0.35, colors.lightgrey),
                        ],
                    ),
                    Spacer(1, 10),
                ]
            )
        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        mime = "application/pdf"
    else:
        raise Http404
    response = HttpResponse(stream.getvalue(), content_type=mime)
    response["Content-Disposition"] = f'attachment; filename="finance.{fmt}"'
    response["Cache-Control"] = "private, no-store"
    return response
