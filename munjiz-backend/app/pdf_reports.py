"""Arabic RTL PDFs: meeting minutes + weekly executive report (ReportLab).

Identity: deep teal #0B3B39 / teal #14919B / gold #E9B44C / ink #10201F,
Tajawal (headings) + Cairo (body) fetched at Docker build, falling back to
IBM Plex Sans Arabic shipped in app/assets/fonts. Logo (check mark in an
arc/circle) is drawn with PIL. Report numbers: MNJ-YYYYMMDD-####.
"""

from __future__ import annotations

import hashlib
import io
from datetime import date
from pathlib import Path
from typing import Any

from app.config import BRAND_COLORS, BRAND_NAME, BRAND_TAGLINE, FONTS_DIR

DEEP_TEAL = BRAND_COLORS["deep_teal"]
TEAL = BRAND_COLORS["teal"]
GOLD = BRAND_COLORS["gold"]
INK = BRAND_COLORS["ink"]
CLOUD = BRAND_COLORS["cloud"]

_FONT_CANDIDATES = {
    "body": [("Cairo", FONTS_DIR / "Cairo-Variable.ttf"),
             ("Tajawal", FONTS_DIR / "Tajawal-Regular.ttf"),
             ("PlexArabic", FONTS_DIR / "IBMPlexSansArabic-Regular.ttf")],
    "bold": [("Tajawal-Bold", FONTS_DIR / "Tajawal-Bold.ttf"),
             ("Cairo-Bold", FONTS_DIR / "Cairo-Variable.ttf"),
             ("PlexArabic-Bold", FONTS_DIR / "IBMPlexSansArabic-Bold.ttf")],
}


def report_number(seed: str, on: date | None = None) -> str:
    on = on or date.today()
    suffix = int(hashlib.sha256(str(seed).encode()).hexdigest()[:8], 16) % 10000
    return f"MNJ-{on:%Y%m%d}-{suffix:04d}"


def _shape(text: Any) -> str:
    import arabic_reshaper
    from bidi.algorithm import get_display

    return get_display(arabic_reshaper.reshape(str(text if text is not None else "")))


def _register_fonts() -> tuple[str, str]:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    registered = set(pdfmetrics.getRegisteredFontNames())

    def try_font(candidates: list[tuple[str, Path]]) -> str | None:
        for name, path in candidates:
            if name in registered:
                return name
            if path.exists():
                try:
                    pdfmetrics.registerFont(TTFont(name, str(path)))
                    registered.add(name)
                    return name
                except Exception:
                    continue
        return None

    body = try_font(_FONT_CANDIDATES["body"]) or "Helvetica"
    bold = try_font(_FONT_CANDIDATES["bold"]) or "Helvetica-Bold"
    return body, bold


def logo_png(size: int = 480) -> bytes:
    """مُنجِز mark: gold check mark inside a teal arc/circle on deep teal."""
    from PIL import Image, ImageDraw

    S = 960
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")
    deep = (11, 59, 57, 255)
    teal = (20, 145, 155, 255)
    gold = (233, 180, 76, 255)
    draw.rounded_rectangle([40, 40, S - 40, S - 40], radius=200, fill=deep)
    # Open arc (circle with a gap at top-right) in teal.
    box = [S * 0.20, S * 0.20, S * 0.80, S * 0.80]
    draw.arc(box, start=-55, end=305, fill=teal, width=int(S * 0.075))
    # Gold dot closing the arc gap.
    cx, cy, r = S * 0.735, S * 0.265, S * 0.045
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=gold)
    # Check mark.
    draw.line([(S * 0.345, S * 0.52), (S * 0.465, S * 0.645),
               (S * 0.68, S * 0.375)], fill=gold, width=int(S * 0.085),
              joint="curve")
    for x, y in [(S * 0.345, S * 0.52), (S * 0.465, S * 0.645),
                 (S * 0.68, S * 0.375)]:
        rr = S * 0.0425
        draw.ellipse([x - rr, y - rr, x + rr, y + rr], fill=gold)
    img = img.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _build_pdf(*, title: str, subtitle: str, report_no: str,
               kpis: list[tuple[str, str]], sections: list[dict[str, Any]]) -> bytes:
    """sections: [{heading, paragraphs:[str], bullets:[str],
    table:{headers:[str], rows:[[str]], widths:[float]}}] (RTL: columns are
    given right-to-left and reversed for ReportLab's LTR grid)."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (Image as RLImage, PageBreak, Paragraph,
                                    SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    body_font, bold_font = _register_fonts()
    deep, teal, gold, ink = (colors.HexColor(c) for c in (DEEP_TEAL, TEAL, GOLD, INK))
    cloud = colors.HexColor(CLOUD)

    styles = {
        "brand": ParagraphStyle("brand", fontName=bold_font, fontSize=22,
                                leading=28, textColor=colors.white, alignment=TA_RIGHT),
        "tagline": ParagraphStyle("tagline", fontName=body_font, fontSize=10,
                                  leading=15, textColor=colors.HexColor("#CFE8E6"),
                                  alignment=TA_RIGHT),
        "title": ParagraphStyle("title", fontName=bold_font, fontSize=16,
                                leading=23, textColor=deep, alignment=TA_RIGHT,
                                spaceBefore=10, spaceAfter=2),
        "subtitle": ParagraphStyle("subtitle", fontName=body_font, fontSize=10.5,
                                   leading=16, textColor=colors.HexColor("#47615E"),
                                   alignment=TA_RIGHT, spaceAfter=8),
        "heading": ParagraphStyle("heading", fontName=bold_font, fontSize=13,
                                  leading=19, textColor=deep, alignment=TA_RIGHT,
                                  spaceBefore=14, spaceAfter=6),
        "body": ParagraphStyle("body", fontName=body_font, fontSize=11,
                               leading=18, textColor=ink, alignment=TA_RIGHT,
                               spaceAfter=6),
        "bullet": ParagraphStyle("bullet", fontName=body_font, fontSize=11,
                                 leading=18, textColor=ink, alignment=TA_RIGHT,
                                 rightIndent=14, spaceAfter=3),
        "cell": ParagraphStyle("cell", fontName=body_font, fontSize=9.5,
                               leading=14, textColor=ink, alignment=TA_RIGHT),
        "cell_bold": ParagraphStyle("cell_bold", fontName=bold_font, fontSize=9.5,
                                    leading=14, textColor=colors.white,
                                    alignment=TA_RIGHT),
        "kpi_value": ParagraphStyle("kpi_value", fontName=bold_font, fontSize=18,
                                    leading=23, textColor=deep, alignment=TA_CENTER),
        "kpi_label": ParagraphStyle("kpi_label", fontName=body_font, fontSize=9,
                                    leading=13, textColor=colors.HexColor("#47615E"),
                                    alignment=TA_CENTER),
    }

    def p(text: Any, style: str) -> Paragraph:
        return Paragraph(_shape(text), styles[style])

    def footer(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        canvas.setFillColor(deep)
        canvas.rect(0, 0, A4[0], 14 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont(body_font, 8.5)
        canvas.drawRightString(A4[0] - 15 * mm, 8 * mm,
                               _shape(f"{BRAND_NAME} — {BRAND_TAGLINE}"))
        canvas.drawString(15 * mm, 8 * mm, f"{report_no}  |  {doc.page}")
        canvas.setFillColor(gold)
        canvas.rect(0, 14 * mm, A4[0], 1.2 * mm, stroke=0, fill=1)
        canvas.restoreState()

    story: list[Any] = []
    banner = Table(
        [[RLImage(io.BytesIO(logo_png()), width=17 * mm, height=17 * mm),
          [p(BRAND_NAME, "brand"), p(BRAND_TAGLINE, "tagline")]]],
        colWidths=[22 * mm, 148 * mm])
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), deep),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("ROUNDEDCORNERS", [6, 6, 6, 6]),
        ("LINEBELOW", (0, 0), (-1, 0), 2.5, gold),
    ]))
    story += [banner, p(title, "title"), p(subtitle, "subtitle")]

    if kpis:
        tiles = [[p(value, "kpi_value"), ] for value, _ in reversed(kpis)]
        labels = [[p(label, "kpi_label")] for _, label in reversed(kpis)]
        # One row: each cell stacks value over label (RTL order reversed).
        row = [[p(v, "kpi_value"), p(lbl, "kpi_label")]
               for v, lbl in reversed(kpis)]
        del tiles, labels
        width = 170 * mm / max(1, len(kpis))
        kpi_table = Table([row], colWidths=[width] * len(kpis))
        kpi_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), cloud),
            ("BOX", (0, 0), (-1, -1), 0.7, teal),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C9DEDB")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("ROUNDEDCORNERS", [5, 5, 5, 5]),
        ]))
        story += [kpi_table, Spacer(1, 4 * mm)]

    for section in sections:
        if section.get("page_break_before"):
            story.append(PageBreak())
        if section.get("heading"):
            story.append(p(section["heading"], "heading"))
        for para in section.get("paragraphs") or []:
            if str(para).strip():
                story.append(p(para, "body"))
        for bullet in section.get("bullets") or []:
            if str(bullet).strip():
                story.append(p(f"•  {bullet}", "bullet"))
        table = section.get("table")
        if table and table.get("rows"):
            headers = list(reversed(table["headers"]))
            rows = [list(reversed(row)) for row in table["rows"]]
            widths = list(reversed(table.get("widths") or []))
            total = sum(widths) or 1
            col_widths = [170 * mm * w / total for w in widths] if widths else None
            data = [[p(h, "cell_bold") for h in headers]] + [
                [p(cell, "cell") for cell in row] for row in rows]
            grid = Table(data, colWidths=col_widths, repeatRows=1)
            grid.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), teal),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1),
                 [colors.white, colors.HexColor("#EDF5F4")]),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C9DEDB")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ]))
            story.append(grid)
        elif table is not None:
            story.append(p("لا توجد بيانات في هذا القسم بعد.", "body"))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=15 * mm,
                            leftMargin=15 * mm, topMargin=14 * mm,
                            bottomMargin=20 * mm,
                            title=f"{BRAND_NAME} — {title}", author=BRAND_NAME)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def minutes_pdf(meeting: dict[str, Any], tasks: list[dict[str, Any]]) -> tuple[bytes, str]:
    """محضر اجتماع. Returns (pdf_bytes, report_number)."""
    report_no = report_number(f"minutes:{meeting.get('id','')}")
    done = sum(1 for t in tasks if t.get("status") == "منجزة")
    overdue = sum(1 for t in tasks if t.get("is_overdue"))
    participants = "، ".join(meeting.get("participants") or []) or "—"
    sections = [
        {"heading": "بيانات الاجتماع", "table": {
            "headers": ["البند", "التفاصيل"],
            "rows": [
                ["معرّف الاجتماع", meeting.get("id", "")],
                ["التاريخ", meeting.get("date", "")],
                ["البيئة / الجهة", meeting.get("environment", "") or "—"],
                ["الحالة", meeting.get("status", "")],
                ["الحضور", participants],
                ["رقم التقرير", report_no],
            ], "widths": [1, 2.6]}},
        {"heading": "الملخص التنفيذي",
         "paragraphs": [meeting.get("summary") or "لا يوجد ملخص بعد — شغّل التحليل ثم اعتمد المحضر."]},
        {"heading": "القرارات المعتمدة",
         "bullets": meeting.get("decisions") or ["لا قرارات مسجلة بعد."]},
        {"heading": "المهام والمسؤوليات", "table": {
            "headers": ["المعرّف", "المهمة", "المسؤول", "الموعد", "الأولوية", "الحالة"],
            "rows": [[t.get("id", ""), t.get("title", ""), t.get("owner", "") or "—",
                      t.get("due_date", "") or "—", t.get("priority", ""),
                      t.get("effective_status", t.get("status", ""))]
                     for t in tasks],
            "widths": [1.05, 2.3, 1.15, 1.05, 0.8, 0.9]}},
        {"heading": "المخاطر والعوائق",
         "bullets": meeting.get("risks") or ["لا مخاطر مسجلة."]},
    ]
    pdf = _build_pdf(
        title=f"محضر اجتماع — {meeting.get('title', '')}",
        subtitle=f"{meeting.get('environment', '')}  •  {meeting.get('date', '')}  •  "
                 f"الحالة: {meeting.get('status', '')}",
        report_no=report_no,
        kpis=[(str(len(tasks)), "مهمة"), (str(done), "منجزة"),
              (str(overdue), "متأخرة"),
              (str(len(meeting.get("decisions") or [])), "قرار")],
        sections=sections)
    return pdf, report_no


def weekly_pdf(report: dict[str, Any]) -> tuple[bytes, str]:
    """تقرير أسبوعي تنفيذي. ``report`` is the /reports/weekly payload."""
    report_no = report_number(f"weekly:{report.get('week_label','')}:{date.today()}")
    kpis = report.get("kpis") or {}
    sections = [
        {"heading": "أبرز النقاط", "bullets": report.get("highlights_ar") or []},
        {"heading": "المهام المتأخرة", "table": {
            "headers": ["المعرّف", "المهمة", "المسؤول", "الموعد", "البيئة"],
            "rows": [[t.get("id", ""), t.get("title", ""), t.get("owner", "") or "—",
                      t.get("due_date", "") or "—", t.get("environment", "")]
                     for t in report.get("overdue") or []],
            "widths": [1.05, 2.4, 1.25, 1.05, 0.9]}},
        {"heading": "الأداء حسب المسؤول", "table": {
            "headers": ["المسؤول", "الإجمالي", "المنجز", "المتأخر"],
            "rows": [[r.get("name", ""), str(r.get("total", 0)),
                      str(r.get("done", 0)), str(r.get("overdue", 0))]
                     for r in report.get("by_person") or []],
            "widths": [2.2, 1, 1, 1]}},
        {"heading": "الأداء حسب البيئة", "table": {
            "headers": ["البيئة", "الإجمالي", "المنجز", "المتأخر"],
            "rows": [[r.get("environment", ""), str(r.get("total", 0)),
                      str(r.get("done", 0)), str(r.get("overdue", 0))]
                     for r in report.get("by_environment") or []],
            "widths": [2.2, 1, 1, 1]}},
        {"heading": "قرارات حديثة",
         "bullets": [d.get("text", "") if isinstance(d, dict) else str(d)
                     for d in report.get("decisions_recent") or []]
         or ["لا قرارات حديثة."]},
    ]
    pdf = _build_pdf(
        title="التقرير الأسبوعي التنفيذي",
        subtitle=f"{report.get('week_label', '')}  •  رقم التقرير: {report_no}",
        report_no=report_no,
        kpis=[(str(kpis.get("total", 0)), "إجمالي المهام"),
              (str(kpis.get("done", 0)), "منجزة"),
              (str(kpis.get("overdue", 0)), "متأخرة"),
              (f"{kpis.get('completion_rate', 0)}%", "نسبة الإنجاز")],
        sections=sections)
    return pdf, report_no


def user_manual_pdf() -> tuple[bytes, str]:
    """دليل استخدام مُنجِز — Arabic user manual (>=6 pages, brand identity).

    Sections: roles, workflow, meetings/approval, tasks, evaluation,
    workload, risk, scheduling/notifications, WhatsApp, privacy, data
    quality/backup, FAQ. Returns (pdf_bytes, report_number).
    """
    report_no = report_number("user-manual")
    sections: list[dict[str, Any]] = [
        {"heading": "ما هو مُنجِز؟",
         "paragraphs": [
             "مُنجِز نظام إدارة التزامات وقرارات عربي يحوّل نص الاجتماع إلى قرارات "
             "ومهام بمسؤولين ومواعيد استحقاق، ثم يتتبعها حتى الإغلاق. "
             "الفكرة بسيطة: الاجتماع الذي ينتهي دون مسؤول وموعد لكل مهمة "
             "يتحول إلى متابعات ضائعة؛ مُنجِز يغلق هذه الفجوة بخطوات "
             "واضحة: إدخال النص، تحليل آلي، مراجعة بشرية، اعتماد، ثم "
             "متابعة وتذكير وتقارير.",
             "يعمل النظام في ثلاث بيئات إثبات: إدارة تعليمية، ومبيعات، "
             "وجهة حكومية، لكنه قابل للاستخدام في أي فريق يعقد اجتماعات "
             "دورية ويحتاج تتبعًا منظمًا للقرارات والتكليفات. لا يُرسل "
             "النظام أي بريد أو تذكير من تلقاء نفسه قبل الاعتماد البشري؛ "
             "الإنسان في الحلقة دائمًا.",
         ],
         "bullets": [
             "استخراج القرارات والمهام والمخاطر من نص الاجتماع بالعربية.",
             "مستخرج حتمي بديل يعمل دون أي مفتاح ذكاء اصطناعي، واستخراج "
             "مهيكل عبر Gemini عند تهيئته.",
             "لوحة قيادة بمؤشرات اليوم والمتأخر ونسبة الإنجاز حسب الشخص "
             "والبيئة.",
             "محاضر اجتماعات وتقارير أسبوعية PDF بهوية بصرية موحدة.",
             "تحليلات شفافة: جودة الاستخراج، عبء العمل، مخاطر المهام، "
             "جدولة أسبوعية بكتل تركيز، وجودة البيانات.",
         ]},
        {"heading": "الأدوار والصلاحيات", "page_break_before": True,
         "paragraphs": [
             "يُدار الدخول برمز تحقق يُرسل إلى البريد المسجل (دون كلمات "
             "مرور)، ويُحدد الدور من صفحة الأشخاص أو قائمة بريد الإدارة. "
             "في الوضع التجريبي (دون مفتاح جلسة) يكون الدخول مفتوحًا "
             "بصلاحية إدارة للعرض فقط، ويجب تفعيل الدخول قبل أي استخدام "
             "حقيقي.",
         ],
         "table": {
             "headers": ["الدور", "يستطيع", "لا يستطيع"],
             "rows": [
                 ["إدارة", "كل شيء: الأشخاص، الحذف، المزامنة، النسخ "
                  "الاحتياطي، إعادة البيانات التجريبية، سجل التدقيق",
                  "—"],
                 ["عضو", "إنشاء الاجتماعات وتحليلها واعتمادها، إنشاء "
                  "المهام وتعديلها، إرسال التذكيرات، استيراد واتساب",
                  "الحذف، المزامنة اليدوية، النسخ الاحتياطي"],
                 ["مراقب", "الاطلاع على اللوحات والتقارير والتحليلات فقط",
                  "أي تعديل أو إنشاء أو إرسال"],
             ], "widths": [1, 2.6, 1.6]}},
        {"heading": "سير العمل من الاجتماع إلى الإنجاز",
         "page_break_before": True,
         "paragraphs": [
             "الخطوة الأولى: أنشئ اجتماعًا بعنوانه وتاريخه وبيئته "
             "وحضوره، والصق نصه بصيغة «الاسم: ما قاله» سطرًا لكل متحدث "
             "إن أمكن، أو ارفع تسجيلًا صوتيًا ليُفرَّغ نصيًا عند تهيئة "
             "Gemini. كلما كان النص صريحًا في الإسناد («المسؤول: سارة عن "
             "إرسال… قبل الخميس») كان الاستخراج أدق.",
             "الخطوة الثانية: شغّل التحليل. يستخرج النظام ملخصًا "
             "تنفيذيًا وقرارات ومهام مقترحة (عنوان، مسؤول، موعد، "
             "أولوية) ومخاطر، ويحوّل المواعيد النسبية مثل «غدًا» و«قبل "
             "الخميس» و«خلال أسبوع» إلى تواريخ فعلية نسبة إلى تاريخ "
             "الاجتماع. التحليل لا ينشئ مهام ولا يرسل شيئًا؛ إنه مسودة "
             "للمراجعة.",
             "الخطوة الثالثة: راجع المسودة وعدّلها: صحّح العناوين "
             "والمسؤولين والمواعيد والأولويات، واحذف ما لا يلزم. "
             "الخطوة الرابعة: اعتمد الاجتماع؛ عندها فقط تُنشأ المهام "
             "والقرارات فعليًا، وتُجدول أحداث تقويم وتُرسل تذكيرات "
             "الإسناد عند ربط Apps Script. إعادة الاعتماد لا تكرر "
             "المهام ذات العنوان نفسه.",
             "الخطوة الخامسة: المتابعة اليومية من لوحة القيادة "
             "والإشعارات: مهام اليوم، المتأخرة، عالية الأولوية، وغير "
             "المسندة، مع تقرير أسبوعي ومحضر PDF لكل اجتماع.",
         ]},
        {"heading": "إدارة المهام اليومية", "page_break_before": True,
         "paragraphs": [
             "لكل مهمة مسؤول وموعد وأولوية (عالية/متوسطة/منخفضة) "
             "وحالة: جديدة، قيد التنفيذ، منجزة، أو ملغاة، وتظهر "
             "المتأخرة تلقائيًا عندما يمر موعدها دون إنجاز. يمكن "
             "إنشاء مهمة يدويًا دون اجتماع، وتعديل أي حقل، وتصفية "
             "القائمة بالحالة أو المسؤول أو البيئة أو البحث النصي.",
             "لوحة القيادة تلخص: مستحق اليوم، المتأخر، قيد التنفيذ، "
             "المنجز، ونسبة الإنجاز، مع توزيع حسب الشخص والبيئة وقائمة "
             "المستحق خلال سبعة أيام. كل إجراء مهم يُسجل في سجل تدقيق "
             "يبين الفاعل والدور والوقت، دون تسجيل أي أسرار.",
         ],
         "bullets": [
             "غيّر الحالة إلى «منجزة» فور الإغلاق ليُسجل تاريخ الإنجاز.",
             "المهمة بلا مسؤول أو بلا موعد تظهر في تنبيهات جودة "
             "البيانات حتى تُستكمل.",
             "الحذف للإدارة فقط؛ الإلغاء بديل آمن يبقي الأثر في السجل.",
         ]},
        {"heading": "تقييم جودة الاستخراج", "page_break_before": True,
         "paragraphs": [
             "صفحة التقييم تشغّل المستخرج حيًّا على مجموعة ذهبية "
             "مُعلَّمة يدويًا من اجتماعات المحاكاة الثلاثة (تعليم/ "
             "مبيعات/حكومي) وتحسب الدقة والاستدعاء وF1 للمهام "
             "والقرارات، إجمالًا وحسب البيئة، مع جدول مطابقة يعرض كل "
             "مهمة متوقعة وما قابله في الاستخراج ودرجة التشابه.",
             "المطابقة عربية واعية: تُزال التشكيلات وعلامات الترقيم "
             "وتُوحَّد الهمزات والتاء المربوطة، ثم يُقاس تشابه الكلمات "
             "(جاكارد) بمطابقة واحد-لواحد. عند تهيئة Gemini يُقيَّم "
             "بالمنهجية نفسها للمقارنة العادلة؛ ودون مفتاح يظهر أداء "
             "المستخرج الحتمي فقط مع تنبيه صريح.",
             "تنبيه منهجي: العينة صغيرة ونصوصها صريحة الصياغة، فالأرقام "
             "إثبات مفهوم لا وعد أداء على اجتماعات حقيقية متداخلة "
             "الحوار. الاعتماد البشري يبقى بوابة الجودة.",
         ]},
        {"heading": "عبء العمل وإعادة التوزيع", "page_break_before": True,
         "paragraphs": [
             "درجة عبء كل شخص مجموع موزون شفاف: 12 نقطة عن كل مهمة "
             "مفتوحة، 15 عن كل متأخرة، 8 عن كل مستحقة اليوم، 6 عن كل "
             "عالية الأولوية، بحد أقصى 100. المستويات: متوازن دون 50، "
             "مرتفع 50–74، مُنهك 75 فأكثر، مع تنبيهات نصية تشرح سبب "
             "العبء.",
             "يقترح النظام نقل مهام متأخرة أو عالية الأولوية من "
             "المُثقلين إلى الأقل عبئًا في البيئة نفسها، مع العبء قبل "
             "النقل وبعده. الاقتراح لا يُطبَّق تلقائيًا؛ ويمكن تجربة "
             "«ماذا لو» بمحاكاة نقل مهمة أو تأجيل موعدها دون حفظ أي "
             "تغيير، قبل اتخاذ القرار.",
         ]},
        {"heading": "مخاطر المهام", "page_break_before": True,
         "paragraphs": [
             "لكل مهمة مفتوحة درجة مخاطرة 0–100 تُبنى من عوامل معلنة "
             "بنقاطها: أيام التأخر أو قرب الاستحقاق، الأولوية، عبء "
             "المسؤول أو غيابه، عمر المهمة منذ إنشائها، وعامل البيئة "
             "(الحكومي أعلى لارتباطه بمواعيد نظامية). تعرض الصفحة "
             "العوامل مرتبة بالنقاط حتى يعرف المدير لماذا ارتفعت "
             "المخاطرة وما التدخل الأنسب: إسناد، تأجيل متفق عليه، "
             "تخفيف عبء، أو تصعيد.",
             "المستويات: منخفضة دون 30، متوسطة 30–54، عالية 55–74، "
             "حرجة 75 فأكثر. الدرجة أداة ترتيب أولويات للمتابعة، لا "
             "حكم على الأشخاص؛ مهمة حرجة لدى مسؤول مُنهك تعني غالبًا "
             "مشكلة توزيع لا مشكلة التزام.",
         ]},
        {"heading": "الجدولة الأسبوعية والإشعارات والتقويم",
         "page_break_before": True,
         "paragraphs": [
             "تعرض الجدولة الأيام السبعة القادمة بمهام كل يوم مرتبة "
             "بالمخاطرة، وتقترح كتل تركيز من ساعة ونصف لأعلى المهام "
             "مخاطرة قبل موعدها، بحد كتلتين للشخص يوميًا، دون جدولة "
             "يوم الجمعة (عطلة نهاية الأسبوع السعودية) وبخفة يوم "
             "السبت، مع تجنب الأيام المزدحمة بثلاث مهام مستحقة فأكثر.",
             "يمكن تنزيل ملف تقويم ICS يضم حدثًا لكل مهمة مفتوحة "
             "بموعدها (وكتل التركيز اختيارًا) لاستيراده في Google "
             "Calendar أو Outlook. ومركز الإشعارات يجمع المتأخر "
             "والمستحق اليوم وعالي الأولوية وغير المسند والمستحق "
             "قريبًا مرتبًا بالخطورة مع رسالة عربية لكل تنبيه.",
         ]},
        {"heading": "واتساب: الاستيراد والأوامر والتذكيرات",
         "page_break_before": True,
         "paragraphs": [
             "يمكن لصق محادثة واتساب مُصدَّرة (بصيغ التاريخ العربية "
             "والإنجليزية الشائعة) ليحلّلها النظام كاجتماع: رسائل "
             "بمرسليها وأوقاتها، مع تخطي رسائل النظام والوسائط "
             "وتنبيه بذلك، ثم مهام مقترحة بمصدرها ونصها الأصلي "
             "تُعتمد بشريًا قبل إنشائها.",
             "عند ربط WhatsApp Business Platform تصل الرسائل الواردة "
             "إلى صندوق وارد تُستخرج منه مسودات مهام لا تُنشأ إلا "
             "بالاعتماد، وتعمل أوامر عربية بسيطة: «تم» لإنجاز أحدث "
             "مهمة، «أجل» لتأجيلها يومًا، «مهامي» لعرض المفتوح، "
             "«ملخص» لملخص اليوم. لا تُرسل أي رسالة إلا لمن وافق "
             "صراحة (opt-in)، وخارج نافذة 24 ساعة من آخر رسالة واردة "
             "لا تُرسل إلا قوالب معتمدة من Meta. أرقام الهواتف تظهر "
             "مقنّعة دائمًا في الواجهات والسجلات.",
         ]},
        {"heading": "الخصوصية والأمان", "page_break_before": True,
         "bullets": [
             "الدخول برمز تحقق بريدي؛ لا كلمات مرور تُحفظ أو تُطلب في "
             "المحادثات.",
             "التحليل لا يرسل شيئًا؛ الإرسال (تقويم/تذكيرات/واتساب) "
             "يحدث بعد الاعتماد البشري فقط، وواتساب بعد موافقة "
             "المستلم صراحة.",
             "سجل تدقيق لكل إجراء مهم، مع تنقية تلقائية لأي سر يظهر "
             "في النصوص المسجلة.",
             "التسجيلات الصوتية لا تُحفظ ولا تُسجل في السجلات؛ "
             "تُفرَّغ نصيًا ثم تُهمل.",
             "بيانات المحاكاة بأسماء وبريد تجريبي (@example.com)؛ "
             "استبدلها قبل الاستخدام الحقيقي ولا ترفع بيانات جهة "
             "حقيقية إلى بيئة عرض عامة.",
             "النسخ الاحتياطي والاستيراد وإعادة البيانات التجريبية "
             "لصلاحية الإدارة فقط وتُسجل في التدقيق.",
         ]},
        {"heading": "جودة البيانات والنسخ الاحتياطي والتصدير",
         "page_break_before": True,
         "paragraphs": [
             "صفحة جودة البيانات ترصد: مهام بلا مسؤول، بلا موعد، "
             "مكررة، متأخرة بلا مسؤول، وبريدًا تجريبيًا، مع درجة "
             "جودة موثقة الحساب وإصلاحات آمنة بضغطة: إلغاء النسخ "
             "المكررة الزائدة، موعد مبدئي بعد سبعة أيام لما لا موعد "
             "له، وإسناد غير المسندة للأقل عبئًا في بيئتها. البريد "
             "التجريبي يُستبدل يدويًا لأنه قرار هوية لا إصلاح آلي.",
             "يمكن للإدارة تصدير نسخة احتياطية JSON كاملة واستيرادها "
             "للاستعادة أو النقل، وتصدير مصنف Excel عربي الاتجاه "
             "بأوراق: ملخص، المهام، الاجتماعات، جودة الاستخراج، عبء "
             "العمل، المخاطر، وتوليد ملخص بحثي عربي/إنجليزي من "
             "المؤشرات وأرقام التقييم الحية دون إحصاءات مخترعة.",
         ]},
        {"heading": "أسئلة شائعة", "page_break_before": True,
         "bullets": [
             "لماذا لم تُنشأ المهام بعد التحليل؟ لأن التحليل مسودة؛ "
             "الاعتماد البشري هو ما ينشئها ويرسل التذكيرات.",
             "هل يعمل دون Gemini؟ نعم، بالمستخرج الحتمي البديل، "
             "وخصوصًا مع نصوص صريحة الإسناد والمواعيد.",
             "لماذا موعد مهمة بعد أسبوع رغم أن النص لم يذكر موعدًا؟ "
             "هو موعد افتراضي موسوم بأنه يحتاج استكمالًا؛ عدّله في "
             "المراجعة قبل الاعتماد.",
             "هل تُرسل تذكيرات واتساب تلقائيًا؟ لا؛ يلزم ربط حساب "
             "أعمال وقوالب معتمدة وموافقة كل مستلم، ووضع الاختبار "
             "مفعّل افتراضيًا.",
             "ما الفرق بين الحالة والحالة الفعلية؟ الفعلية تُظهر "
             "«متأخرة» تلقائيًا عند مرور الموعد دون إنجاز.",
             "كيف أبدأ من جديد للعرض؟ الإدارة تعيد تحميل سيناريوهات "
             "المحاكاة الثلاثة من إعدادات البيانات التجريبية.",
         ]},
    ]
    pdf = _build_pdf(
        title="دليل استخدام مُنجِز",
        subtitle=f"نظام إدارة الالتزامات والقرارات  •  رقم الدليل: {report_no}",
        report_no=report_no,
        kpis=[("3", "أدوار صلاحيات"), ("3", "بيئات إثبات"),
              ("5", "خطوات سير العمل"), ("100", "سقف درجتي العبء والمخاطرة")],
        sections=sections)
    return pdf, report_no
