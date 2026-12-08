from datetime import date
from html import escape
from io import BytesIO
from pathlib import Path
from threading import Lock

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate

from app.schemas.session_insights_review import SessionInsightsReviewResponse

FONT = TTFont(
    "Moodi Noto Sans",
    str(Path(__file__).resolve().parents[1] / "assets/summary_pdf/NotoSans-Regular.ttf"),
)
pdfmetrics.registerFont(FONT)
_PDF_BUILD_LOCK = Lock()

BODY = ParagraphStyle("Summary body", fontName=FONT.fontName, fontSize=11, leading=16)
TITLE = ParagraphStyle("Summary title", parent=BODY, fontSize=24, leading=30, spaceAfter=8)
META = ParagraphStyle("Summary metadata", parent=BODY, textColor=HexColor("#5E566B"), spaceAfter=12)
HEADING = ParagraphStyle(
    "Summary heading",
    parent=BODY,
    fontSize=14,
    leading=20,
    spaceBefore=9,
    spaceAfter=6,
    textColor=HexColor("#483385"),
    keepWithNext=True,
)
BULLET = ParagraphStyle(
    "Summary point",
    parent=BODY,
    leftIndent=14,
    bulletIndent=0,
    bulletFontName=FONT.fontName,
    spaceAfter=7,
)


class SummaryPdfTextError(ValueError):
    """The PDF font cannot render one or more characters in the summary."""


def render_summary_pdf(
    summary: SessionInsightsReviewResponse, session_date: date, coverage: str | None
) -> bytes:
    def text_paragraph(text: str, style: ParagraphStyle, bullet: str | None = None) -> Paragraph:
        if any(not char.isspace() and ord(char) not in FONT.face.charToGlyph for char in text):
            raise SummaryPdfTextError
        safe_text = "<br/>".join(escape(line) for line in text.splitlines())
        return Paragraph(safe_text, style, bulletText=bullet)

    def page_number(canvas, document) -> None:
        canvas.setFont(FONT.fontName, 9)
        canvas.setFillColor(HexColor("#5E566B"))
        canvas.drawRightString(A4[0] - document.rightMargin, 35, f"Moodi  /  {document.page}")

    draft = summary.draft_id.removeprefix("sha256:")[:12]
    pages: list[Flowable] = [
        text_paragraph("Moodi session summary", TITLE),
        text_paragraph(
            f"{session_date.isoformat()}  ·  Revision {summary.revision}  ·  {draft}", META
        ),
    ]
    if coverage:
        pages.append(text_paragraph(coverage, META))
    for section in summary.sections:
        points = [item.displayed_text for item in section.items if item.displayed_text]
        if points:
            pages.append(text_paragraph(section.heading, HEADING))
            pages.extend(text_paragraph(point, BULLET, "•") for point in points)
    if not any(item.displayed_text for section in summary.sections for item in section.items):
        pages.append(text_paragraph("No summary points are available.", BODY))

    output = BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=A4,
        topMargin=52,
        bottomMargin=60,
        leftMargin=54,
        rightMargin=54,
        title="Moodi session summary",
        author="Moodi",
        invariant=True,
    )
    # ReportLab's registered TrueType font keeps a subset per document.
    with _PDF_BUILD_LOCK:
        document.build(pages, onFirstPage=page_number, onLaterPages=page_number)
    return output.getvalue()
