"""Per-student monthly AI PDF reports.

Text is written by Google Gemini (GEMINI_API_KEY) grounded strictly in the
student's sheet record + scored prediction + improvement plan. If no key is
configured or the API fails, a structured Arabic template built from the same
real data is used so the feature never breaks.

The PDF accumulates one section per month: cover page + one new page per
monthly report, rendered with reportlab + arabic-reshaper + python-bidi and
the bundled IBM Plex Sans Arabic fonts (OFL, see assets/fonts/OFL.txt).
"""

from __future__ import annotations

import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from backend.core.config import get_settings

FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
FONT_REGULAR = FONTS_DIR / "IBMPlexSansArabic-Regular.ttf"
FONT_BOLD = FONTS_DIR / "IBMPlexSansArabic-Bold.ttf"

NAVY = "#091830"
NAVY_2 = "#0f2547"
TEAL = "#0d9488"
TEAL_LIGHT = "#14b8a6"
CANVAS = "#faf9f7"
RISK_COLORS = {"Low": "#16a34a", "Medium": "#d97706", "High": "#dc2626"}
RISK_AR = {"Low": "منخفضة", "Medium": "متوسطة", "High": "عالية"}

REPORT_SECTIONS = [
    "ملخص الحالة",
    "تحليل عوامل الخطر",
    "نقاط القوة",
    "خطة التدخل",
    "توصيات للأسرة والمعلم",
    "مؤشرات متابعة الشهر القادم",
]

# ---------------------------------------------------------------- AI text --


def _student_facts(student: dict[str, Any], prediction: dict[str, Any]) -> dict[str, Any]:
    keys = [
        "student_id", "school", "subject", "age", "sex", "G1", "G2", "absences",
        "failures", "studytime", "traveltime", "health", "freetime", "goout",
        "famrel", "schoolsup", "famsup", "paid", "activities", "internet",
        "higher", "guardian", "Medu", "Fedu",
    ]
    facts = {k: student.get(k) for k in keys if student.get(k) not in (None, "")}
    facts["risk_level"] = prediction.get("risk_level")
    facts["risk_percent"] = prediction.get("risk_percent")
    facts["top_drivers"] = prediction.get("top_risk_drivers") or prediction.get("top_drivers")
    return facts


def _gemini_prompt(student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any], month: str) -> str:
    facts = _student_facts(student, prediction)
    return (
        "أنت أخصائي تربوي في مدارس الرياض تكتب تقرير متابعة شهري رسمي عن طالب "
        f"لشهر {month}. اكتب بالعربية الفصحى المهنية، وبأسلوب داعم غير وصمي.\n"
        "قواعد صارمة:\n"
        "- استخدم فقط البيانات المعطاة أدناه؛ لا تخترع أي معلومة أو رقم أو حدث.\n"
        "- الطالب معروف بمعرّف مجهّل فقط؛ لا تذكر أي اسم.\n"
        "- درجة الخطورة مؤشر إنذار مبكر احتمالي مساند للقرار التربوي وليست حكمًا نهائيًا؛ اذكر ذلك صراحة في ملخص الحالة.\n"
        "- لا تذكر أي عادات أو سلوكيات غير موجودة في البيانات.\n"
        "اكتب التقرير بهذه الأقسام بالضبط، كل عنوان في سطر مستقل يبدأ بـ ## ثم فقرة أو نقاط قصيرة:\n"
        + "\n".join(f"## {s}" for s in REPORT_SECTIONS)
        + "\n\nبيانات الطالب والمؤشرات:\n"
        + json.dumps(facts, ensure_ascii=False)
        + "\n\nخطة التحسين المقترحة من النظام:\n"
        + json.dumps(plan, ensure_ascii=False)[:4000]
    )


def _call_gemini(prompt: str) -> str | None:
    settings = get_settings()
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        return None
    configured = settings.GEMINI_MODEL.strip() or "gemini-2.5-flash"
    models = [configured, "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    response = None
    try:
        with httpx.Client(timeout=90.0) as client:
            for model in dict.fromkeys(models):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                response = client.post(
                    url,
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 4096},
                    },
                )
                if response.status_code < 400:
                    break
                print(f"Gemini model {model} failed: HTTP {response.status_code} {response.text[:300]}")
        if response is None or response.status_code >= 400:
            return None
        data = response.json()
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        return text or None
    except Exception:
        return None


def _fallback_text(student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any], month: str) -> str:
    facts = _student_facts(student, prediction)
    level = str(prediction.get("risk_level", ""))
    percent = prediction.get("risk_percent")
    actions = plan.get("immediate_actions_48h") or []
    action_lines = "\n".join(
        f"- {a.get('action_ar', a) if isinstance(a, dict) else a}" for a in actions[:4]
    ) or "- متابعة أسبوعية مع المرشد الطلابي ومراجعة المؤشرات."
    drivers = facts.get("top_drivers") or "غير متاحة"
    if isinstance(drivers, list):
        drivers = "، ".join(str(d.get("label_ar", d)) if isinstance(d, dict) else str(d) for d in drivers)
    return (
        f"## ملخص الحالة\n"
        f"يتناول هذا التقرير حالة الطالب {facts.get('student_id')} في مادة {facts.get('subject', '—')} "
        f"لشهر {month}. درجة خطورة التعثر التقديرية {percent}% (مستوى {RISK_AR.get(level, level)}). "
        "هذا المؤشر أداة إنذار مبكر احتمالية مساندة للقرار التربوي وليس حكمًا نهائيًا على الطالب.\n"
        f"## تحليل عوامل الخطر\nأبرز العوامل المؤثرة في المؤشر: {drivers}. "
        f"درجة الفترة الأولى G1 = {facts.get('G1', '—')}، وعدد مرات الغياب {facts.get('absences', '—')}، "
        f"ومرات الرسوب السابقة {facts.get('failures', '—')}.\n"
        "## نقاط القوة\nيُبنى التدخل على متابعة نقاط التحسن في المؤشرات القابلة للقياس خلال الشهر، "
        "ومشاركة الطالب في تحديد أهداف أسبوعية واقعية.\n"
        f"## خطة التدخل\n{action_lines}\n"
        "## توصيات للأسرة والمعلم\nمتابعة الحضور والواجبات أسبوعيًا، والتواصل مع المرشد الطلابي عند ملاحظة أي تراجع، "
        "وتعزيز أي تقدم مهما كان بسيطًا.\n"
        "## مؤشرات متابعة الشهر القادم\nإعادة قياس درجة الخطورة، ومراجعة الغياب ودرجات التقييمات القصيرة، "
        "ومقارنتها بمؤشرات هذا الشهر لتحديد استمرار خطة التدخل أو تعديلها."
    )


def generate_report_text(
    student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any], month: str
) -> tuple[str, bool]:
    """Return (report_text, ai_used)."""
    text = _call_gemini(_gemini_prompt(student, prediction, plan, month))
    if text:
        return text, True
    return _fallback_text(student, prediction, plan, month), False


# ------------------------------------------------------------------- PDF --


def _shape(text: str) -> str:
    import arabic_reshaper
    from bidi.algorithm import get_display

    return get_display(arabic_reshaper.reshape(str(text)))


def _register_fonts() -> tuple[str, str]:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    if "PlexArabic" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("PlexArabic", str(FONT_REGULAR)))
        pdfmetrics.registerFont(TTFont("PlexArabic-Bold", str(FONT_BOLD)))
    return "PlexArabic", "PlexArabic-Bold"


def _parse_sections(text: str) -> list[tuple[str, list[str]]]:
    """Split report text into (heading, paragraphs) by ## headings."""
    sections: list[tuple[str, list[str]]] = []
    current: tuple[str, list[str]] | None = None
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("##"):
            current = (line.lstrip("#").strip(), [])
            sections.append(current)
        else:
            if current is None:
                current = ("ملخص الحالة", [])
                sections.append(current)
            current[1].append(line.lstrip("-• ").strip())
    return sections or [("ملخص الحالة", [str(text)])]


def render_student_pdf(student_id: str, monthly_sections: list[dict[str, Any]]) -> bytes:
    """Cover page + one new page per monthly section, brand-styled RTL."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    font, font_bold = _register_fonts()
    sections = sorted(monthly_sections, key=lambda s: str(s.get("month", "")))
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(NAVY))
        canvas.rect(0, 0, A4[0], 14 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont(font, 8)
        canvas.drawCentredString(
            A4[0] / 2, 8 * mm,
            _shape(f"مدارس الرياض — نظام نجاح الطلاب | تقرير سري للاستخدام التربوي الداخلي | {generated}"),
        )
        canvas.setFont(font, 8)
        canvas.drawCentredString(A4[0] / 2, 3.8 * mm, _shape(f"صفحة {doc.page}"))
        canvas.restoreState()

    title_style = ParagraphStyle("title", fontName=font_bold, fontSize=24, leading=32,
                                 textColor=colors.white, alignment=TA_CENTER)
    subtitle_style = ParagraphStyle("subtitle", fontName=font, fontSize=13, leading=19,
                                    textColor=colors.HexColor("#c7f0e8"), alignment=TA_CENTER)
    h1 = ParagraphStyle("h1", fontName=font_bold, fontSize=17, leading=24,
                        textColor=colors.HexColor(NAVY), alignment=TA_RIGHT, spaceAfter=4)
    h2 = ParagraphStyle("h2", fontName=font_bold, fontSize=13, leading=19,
                        textColor=colors.HexColor(TEAL), alignment=TA_RIGHT,
                        spaceBefore=12, spaceAfter=4)
    body = ParagraphStyle("body", fontName=font, fontSize=11.5, leading=20,
                          textColor=colors.HexColor("#1f2937"), alignment=TA_RIGHT, spaceAfter=6)
    cell = ParagraphStyle("cell", fontName=font, fontSize=11, leading=16,
                          textColor=colors.HexColor("#1f2937"), alignment=TA_RIGHT)
    cell_bold = ParagraphStyle("cellb", fontName=font_bold, fontSize=11, leading=16,
                               textColor=colors.white, alignment=TA_RIGHT)

    story: list[Any] = []

    # Cover
    cover = Table(
        [[Paragraph(_shape("مدارس الرياض"), title_style)],
         [Paragraph(_shape("نظام نجاح الطلاب — الإنذار المبكر والتدخل"), subtitle_style)],
         [Paragraph(_shape(f"تقرير متابعة الطالب {student_id}"), subtitle_style)]],
        colWidths=[170 * mm],
    )
    cover.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY)),
        ("TOPPADDING", (0, 0), (-1, 0), 22),
        ("BOTTOMPADDING", (0, -1), (-1, -1), 22),
        ("LINEBELOW", (0, 0), (-1, 0), 2, colors.HexColor(TEAL_LIGHT)),
    ]))
    story += [Spacer(1, 18 * mm), cover, Spacer(1, 14 * mm)]
    story.append(Paragraph(_shape("التقارير الشهرية المضمّنة في هذا الملف"), h1))
    rows = [[Paragraph(_shape("الشهر"), cell_bold),
             Paragraph(_shape("مستوى الخطورة"), cell_bold),
             Paragraph(_shape("نسبة الخطورة"), cell_bold),
             Paragraph(_shape("تاريخ الإنشاء"), cell_bold)]]
    for s in sections:
        level = str(s.get("risk_level", ""))
        rows.append([
            Paragraph(_shape(str(s.get("month", ""))), cell),
            Paragraph(_shape(RISK_AR.get(level, level)), cell),
            Paragraph(_shape(f"{s.get('risk_percent', '—')}%"), cell),
            Paragraph(_shape(str(s.get("generated_at", ""))[:10]), cell),
        ])
    table = Table(rows, colWidths=[42.5 * mm] * 4)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(NAVY_2)),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor(CANVAS)]),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story += [table, Spacer(1, 10 * mm),
              Paragraph(_shape("يُضاف تقرير كل شهر جديد صفحةً جديدة داخل هذا الملف نفسه، "
                               "ويبقى رابط الملف ثابتًا في جدول بيانات الطلاب."), body)]

    # Monthly pages
    for s in sections:
        story.append(PageBreak())
        level = str(s.get("risk_level", ""))
        band = Table(
            [[Paragraph(_shape(f"تقرير شهر {s.get('month', '')} — الطالب {student_id}"),
                        ParagraphStyle("band", fontName=font_bold, fontSize=15, leading=21,
                                       textColor=colors.white, alignment=TA_RIGHT))]],
            colWidths=[170 * mm],
        )
        band.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY_2)),
            ("LINEBELOW", (0, 0), (-1, -1), 2.5, colors.HexColor(RISK_COLORS.get(level, TEAL))),
            ("TOPPADDING", (0, 0), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ]))
        story += [band, Spacer(1, 6 * mm)]
        meta = s.get("meta") or {}
        meta_rows = [
            [Paragraph(_shape("المادة"), cell_bold), Paragraph(_shape(str(meta.get("subject", "—"))), cell),
             Paragraph(_shape("مستوى الخطورة"), cell_bold),
             Paragraph(_shape(f"{RISK_AR.get(level, level)} ({s.get('risk_percent', '—')}%)"), cell)],
            [Paragraph(_shape("درجة الفترة الأولى G1"), cell_bold),
             Paragraph(_shape(str(meta.get("G1", "—"))), cell),
             Paragraph(_shape("الغياب"), cell_bold),
             Paragraph(_shape(str(meta.get("absences", "—"))), cell)],
            [Paragraph(_shape("مرات الرسوب"), cell_bold),
             Paragraph(_shape(str(meta.get("failures", "—"))), cell),
             Paragraph(_shape("تاريخ الإنشاء"), cell_bold),
             Paragraph(_shape(str(s.get("generated_at", ""))[:10]), cell)],
        ]
        meta_table = Table(meta_rows, colWidths=[42.5 * mm] * 4)
        meta_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor(TEAL)),
            ("BACKGROUND", (2, 0), (2, -1), colors.HexColor(TEAL)),
            ("ROWBACKGROUNDS", (1, 0), (1, -1), [colors.white, colors.HexColor(CANVAS)]),
            ("ROWBACKGROUNDS", (3, 0), (3, -1), [colors.white, colors.HexColor(CANVAS)]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(meta_table)
        for heading, paragraphs in _parse_sections(str(s.get("text", ""))):
            story.append(Paragraph(_shape(heading), h2))
            for p in paragraphs:
                story.append(Paragraph(_shape(re.sub(r"\*\*(.+?)\*\*", r"\1", p)), body))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=20 * mm, leftMargin=20 * mm, topMargin=16 * mm, bottomMargin=20 * mm,
        title=f"Student report {student_id}", author="Riyadh Schools — Student Success AI",
    )
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
