from decimal import Decimal
from io import BytesIO
from html import escape
from django.http import Http404, HttpResponse
from django.utils import timezone

from .dashboard import costs_by_category
from .presentation import BILLING, VAT, display_tables


def metric_rows(rows):
    # Restore monetary cells in JSON snapshots without changing the saved report.
    from decimal import InvalidOperation

    for_export = []
    for key, value in rows:
        if key != "Credits awaiting VAT review" and isinstance(value, (int, str, Decimal)):
            try:
                amount = Decimal(value)
                if amount.is_finite():
                    value = amount.quantize(Decimal("0.01"))
            except InvalidOperation:
                pass
        for_export.append([key, value])
    return for_export


def export(data, fmt, *, state="Provisional management report"):
    summary_only = fmt == "summary"
    if summary_only:
        fmt = "pdf"
    title = data["title"]
    note = (
        f"{state} · Generated {timezone.now():%Y-%m-%d %H:%M UTC}"
    )
    tables = [
        ("Profit and loss", ["Metric", "Value"], data["summary"]),
        ("Review", ["Check these items"], [[w] for w in data["warnings"]]),
        *display_tables(data, workbook=fmt == "xlsx", summary=summary_only),
    ]
    if summary_only:
        tables.sort(key=lambda t: t[0] == "Review")
    elif "Recognized revenue" in dict(data["summary"]):
        tables.insert(2, ("Costs by category", ["Account", "Category", "Amount"], costs_by_category(data["tables"])))
    tables = [(name, head, metric_rows(rows) if name in ("Profit and loss", VAT, BILLING) else rows)
              for name, head, rows in tables]
    stream = BytesIO()
    if fmt == "xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        book = Workbook()
        book.remove(book.active)
        for name, head, rows in tables:
            sheet = book.create_sheet(name[:31])
            for number, row in enumerate(([title], [note], head, *rows), 1):
                sheet.append(row)
                for col in range(1, len(row) + 1):
                    cell = sheet.cell(number, col)
                    if cell.data_type == "f":
                        cell.data_type = "s"
                    cell.alignment = Alignment(vertical="top", wrap_text=number >= 3)
                    if cell.row <= 3:
                        cell.font = Font(bold=True, color="921D29")
            if len(head) > 1:
                for n in (1, 2):
                    sheet.merge_cells(start_row=n, end_row=n, start_column=1, end_column=len(head))
                    sheet.row_dimensions[n].height = 30
                    sheet.cell(n, 1).alignment = Alignment(vertical="center", wrap_text=True)
            sheet.sheet_view.showGridLines = False
            sheet.sheet_properties.pageSetUpPr.fitToPage = True
            sheet.page_setup.fitToWidth = 1
            sheet.page_setup.fitToHeight = 0
            sheet.page_setup.orientation = "landscape"
            sheet.print_title_rows = "1:3"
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
                width = 85 if len(head) == 1 else 32
                if head[i] in ("Metric", "Description") or (name == "Entry details" and i == 3):
                    width = 52
                sheet.column_dimensions[get_column_letter(i + 1)].width = width
        book.save(stream)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif fmt == "pdf":
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.pagesizes import landscape, A4
        from reportlab.lib import colors

        styles = getSampleStyleSheet()
        styles["Heading2"].textColor = colors.HexColor("#731726")
        styles["Heading2"].keepWithNext = True
        styles["Heading2"].spaceBefore = 5
        styles["BodyText"].fontSize = 9
        styles["BodyText"].leading = 11
        styles["BodyText"].spaceBefore = 0
        from reportlab.lib.styles import ParagraphStyle
        amount_style = ParagraphStyle("Amount", parent=styles["BodyText"], alignment=2)
        header_style = ParagraphStyle("Column", parent=styles["BodyText"], fontName="Helvetica-Bold")

        def cell(value, header=False):
            style = header_style if header else styles["BodyText"]
            if not header and isinstance(value, (Decimal, float)):
                value = f"{value:,.2f}"
                style = amount_style
            return Paragraph(escape(str(value)).replace("\n", "<br/>"), style)

        doc = SimpleDocTemplate(
            stream,
            pagesize=A4 if summary_only else landscape(A4),
            leftMargin=32,
            rightMargin=32,
            topMargin=45,
            bottomMargin=40,
        )

        def footer(c, d):
            c.setFillColor(colors.HexColor("#921D29"))
            width, height = d.pagesize
            c.setFont("Helvetica-Bold", 10)
            c.setFontSize(min(10, (width - 70) * 10 / max(1, c.stringWidth(title, "Helvetica-Bold", 10))))
            c.drawString(35, height - 29, title)
            c.setFont("Helvetica", 8)
            c.drawString(35, 20, note)
            c.drawRightString(width - 35, 20, str(d.page))

        story = []
        for name, head, rows in tables:
            if not rows:
                continue
            story.append(Paragraph(escape(name), styles["Heading2"]))
            body = [[cell(v, True) for v in head]]
            body.extend([cell(v) for v in row] for row in rows)
            weights = [2 if label in ("Description", "Details", "Allocation", "Metric") else 1 for label in head]
            widths = [(doc.width - 12) * w / sum(weights) for w in weights]
            emphasis = [
                ("BACKGROUND", (0, i), (-1, i), colors.HexColor("#F7E1E5"))
                for i, row in enumerate(rows, 1)
                if name == "Profit and loss" and row[0] in ("Gross profit", "Net profit")
            ]
            story.extend(
                [
                    Table(
                        body,
                        colWidths=widths,
                        repeatRows=1,
                        splitInRow=1,
                        style=[
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F9DFE0")),
                            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#FAF7F7")]),
                            *emphasis,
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
    filename = "finance-summary" if summary_only else "finance"
    response["Content-Disposition"] = f'attachment; filename="{filename}.{fmt}"'
    response["Cache-Control"] = "private, no-store"
    return response
