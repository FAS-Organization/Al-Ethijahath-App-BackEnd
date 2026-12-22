"""Branded A4 documents. All monetary values come from the caller."""
import logging
import re
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from threading import Lock
from xml.sax.saxutils import escape

from PIL import Image as PILImage, ImageDraw, ImageFont, features
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table

ASSETS = Path(__file__).parent / "assets"
INK, GREY, RED, LIGHT, RULE, WHITE, ROSE = map(HexColor, (
    "#19242D", "#53616D", "#CA202D", "#F3F6F7", "#D9DFE3", "#FFFFFF", "#FCECEE",
))
WIDTH = 510
LOCK = Lock()
LOG = logging.getLogger(__name__)
# Title, widths in points, numeric columns.
LAYOUTS = {
    "inspection": ("Inspection report", [109, 95, 143, 163], ()),
    "completion": ("Job completion card", [110, 192, 124, 84], (3,)),
    "quotation": ("Quotation", [215, 64, 112, 119], (1, 2, 3)),
    "invoice": ("Invoice", [215, 64, 112, 119], (1, 2, 3)),
    "statement": ("Account statement", [82, 105, 138, 68, 117], (4,)),
    "amc": ("AMC monthly summary", [86, 140, 180, 104], ()),
}


def fonts():
    with LOCK:
        for name, filename in (("AE", "Inter_400Regular.ttf"), ("AEB", "Inter_700Bold.ttf")):
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, str(ASSETS / filename)))


def arabic(text, width, size, color):
    """Shape mixed Arabic/Latin with Pillow's bidi engine, one printable line at a time."""
    if not features.check("raqm"):
        raise RuntimeError("Arabic PDF text requires Pillow with libraqm support")
    font = ImageFont.truetype(str(ASSETS / "DejaVuSans.ttf"), round(size * 4))
    limit = int(width * 4) - 8
    def wrap(line):
        while line:
            stop = min(len(line), max(1, int(width / size * 4)))
            while stop > 1 and font.getlength(line[:stop]) > limit:
                stop -= 1
            if stop < len(line) and line.rfind(" ", 0, stop) > 0:
                stop = line.rfind(" ", 0, stop)
            yield line[:stop]
            line = line[stop:].lstrip()

    images = []
    for paragraph in text.splitlines():
        for line in wrap(paragraph):
            left, top, right, bottom = font.getbbox(line)
            im = PILImage.new("RGBA", (right-left+8, bottom-top+12))
            ImageDraw.Draw(im).text((4-left, 4-top), line, fill=color.bitmap_rgb(), font=font)
            stream = BytesIO()
            im.save(stream, "PNG")
            stream.seek(0)
            image = Image(stream, width=min(width, im.width/4), height=im.height/4)
            image.hAlign = "RIGHT"
            images.append(image)
    return images


def text(value, size=9.5, bold=False, color=INK, right=False, width=WIDTH, keep=False):
    raw = str(value if value is not None else "").strip() or "—"
    if re.search(r"[\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff\ufe70-\ufeff]", raw):
        return arabic(raw, width, size, color)
    return Paragraph(escape(raw).replace("\n", "<br/>"), ParagraphStyle(
        "AE", fontName="AEB" if bold else "AE", fontSize=size,
        leading=size*1.43, textColor=color, alignment=2 if right else 0, keepWithNext=keep,
    ))


def image_file(field, max_w, max_h):
    with field.open("rb") as source:
        buf = BytesIO(source.read())
    w, h = ImageReader(buf).getSize()
    factor = min(max_w/w, max_h/h)
    buf.seek(0)
    return Image(buf, w*factor, h*factor)


def page_design(title, number):
    def draw(canvas, doc):
        canvas.saveState()
        w, h = A4
        canvas.setFillColor(RED)
        canvas.rect(0, h-4, w, 4, stroke=0, fill=1)
        logo = ASSETS / "logo.png"
        if logo.is_file():
            canvas.drawImage(str(logo), 30, h-91, 181, 57, mask="auto", preserveAspectRatio=True)
        else:
            canvas.setFont("AEB", 16)
            canvas.drawString(42, h-65, "Al-Ethijahath")
        canvas.setFont("AEB", 21)
        canvas.setFillColor(INK)
        canvas.drawRightString(w-42, h-58, title)
        if number and number.isascii() and pdfmetrics.stringWidth(number, "AEB", 10) < 302:
            canvas.setFont("AEB", 10)
            canvas.setFillColor(RED)
            canvas.drawRightString(w-42, h-80, number)
        canvas.setStrokeColor(RULE)
        canvas.setLineWidth(.7)
        for y in (h-106, 51):
            canvas.line(42, y, w-42, y)
        canvas.setFillColor(GREY)
        canvas.setFont("AEB", 8)
        canvas.drawString(42, 32, "AL-ETHIJAHATH")
        canvas.setFont("AE", 8)
        canvas.drawRightString(w-42, 32, f"{title}    /    Page {doc.page}")
        canvas.restoreState()
    return draw


def table(rows, widths, style, repeat=0):
    return Table(rows, colWidths=widths, repeatRows=repeat, splitByRow=1, splitInRow=1,
                 style=[("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 7),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 7)] + style)


def details(data):
    pairs = [("Customer", data.get("customer")), ("Site", data.get("address")),
             ("Equipment", data.get("equipment")),
             ("Period", data.get("period"))]
    meta = []
    for key, value in (("Service", data.get("reference")), ("Status", data.get("status")),
                       ("Version", data.get("version"))):
        if value:
            meta.append(f"{key}  {value}")
    if meta:
        pairs.append(("Details", "   /   ".join(meta)))
    if data.get("date"):
        pairs.append(("Date", data["date"].strftime("%d %b %Y")))
    number = str(data.get("number") or "")
    if number and (not number.isascii() or pdfmetrics.stringWidth(number, "AEB", 10) >= 302):
        pairs.insert(0, ("Document ID", number))
    cells = [[text(k.upper(), 8, True, GREY), text(v, 10, k == "Customer", width=396)]
             for k, v in pairs if v]
    return table(cells, [102, 408], [
        ("BACKGROUND", (0, 0), (-1, -1), LIGHT), ("LINEBEFORE", (0, 0), (0, -1), 3, RED),
        ("LEFTPADDING", (0, 0), (0, -1), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ])


def money(value):
    return f"{Decimal(str(value)):,.2f}"


def line_items(kind, rows, widths, numeric):
    output = []
    for index, row in enumerate(rows):
        cells = []
        for i, value in enumerate(row):
            if index and ((kind in ("invoice", "quotation") and i >= 2)
                          or (kind == "statement" and i == 4)):
                value = money(value)
            cells.append(text(value, 8 if not index else 9, not index,
                              INK if index else WHITE, i in numeric, widths[i]-12))
        output.append(cells)
    return table(output, widths, [
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, LIGHT]),
        ("LINEBELOW", (0, 0), (-1, -1), .4, RULE),
    ], repeat=1)


def totals(rows):
    return table([[text(label, 10, True), text(value, 11, True, RED, True)]
                  for label, value in rows], [268, 242], [
        ("BACKGROUND", (0, -1), (-1, -1), ROSE),
        ("LINEABOVE", (0, 0), (-1, 0), .6, RULE),
    ])


def render(kind, data, rows, signatures=()):
    fonts()
    title, widths, numeric = LAYOUTS[kind]
    number = str(data.get("number") or "")
    out = BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, title=f"{title} {number}".strip(), author="Al-Ethijahath",
                            leftMargin=36, rightMargin=36, topMargin=114, bottomMargin=62)
    story = [details(data)]

    def section(label, value):
        if not value:
            return
        story.extend([Spacer(1, 12), text(label, 11, True, RED, keep=True)])
        block = text(value)
        story.extend(block if isinstance(block, list) else [block])

    section("Information", data.get("header"))
    if kind == "inspection":
        section("Reported issue", data.get("issue"))
        section("Inspection notes", data.get("remarks"))
    if kind == "completion":
        section("Work summary", data.get("summary"))
    if kind == "quotation":
        section("Proposed work", data.get("summary"))
    if kind == "amc":
        section("Maintenance overview", data.get("summary"))
    story.append(Spacer(1, 18))
    if len(rows) > 1:
        story.append(line_items(kind, rows, widths, numeric))
    else:
        story.append(text("No entries recorded.", color=GREY))
    if kind in ("quotation", "invoice"):
        story.append(Spacer(1, 10))
        summary = [(label, money(data[key])) for key, label in (
            ("subtotal", "Subtotal"), ("discount", "Discount"), ("tax", "Tax"))]
        summary.append((f"Total ({data['currency']})", money(data["total"])))
        block = totals(summary)
        block.splitByRow = block.splitInRow = 0
        story.append(block)
    if kind == "quotation":
        if data.get("expires"):
            section("Valid until", data["expires"].strftime("%d %b %Y, %H:%M %Z"))
        section("Estimated completion", data.get("estimate"))
        section("Terms", data.get("terms"))
    if kind == "invoice":
        section("Due date", data["due"].strftime("%d %b %Y"))
        section("Payment details", data.get("bank"))
        if data.get("qr"):
            try:
                qr = image_file(data["qr"], 96, 96)
            except Exception:
                LOG.warning("Regional payment image unavailable for invoice %s", number, exc_info=True)
                section("Payment QR", "See Billing in the customer portal.")
            else:
                qr.hAlign = "LEFT"
                story.extend([Spacer(1, 10), qr])
    if kind == "statement" and data.get("balances"):
        story.append(Spacer(1, 14))
        story.append(totals([(f"Outstanding ({currency})", money(value))
                             for currency, value in sorted(data["balances"].items())]))
    if kind == "completion":
        section("Final condition", data.get("condition"))
        section("Additional notes", data.get("extra"))
    if kind in ("inspection", "completion"):
        cells = [(text(caption, 9, True, width=243), image_file(field, 130, 52))
                 for caption, field in signatures]
        if not cells and data.get("status", "").lower() != "approved":
            cells = [(text(role, 9, True), Spacer(1, 50)) for role in ("Technician", "Customer")]
        for i in range(0, len(cells), 2):
            pair = cells[i:i+2]
            story.append(Spacer(1, 24))
            block = table([[cell[1] for cell in pair], [cell[0] for cell in pair]],
                          [255]*len(pair), [("LINEABOVE", (0, 1), (-1, 1), .6, GREY)])
            block.splitByRow = block.splitInRow = 0
            story.append(block)
    section("Notes", data.get("footer"))
    draw = page_design(title, number)
    doc.build(story, onFirstPage=draw, onLaterPages=draw)
    return out.getvalue()
