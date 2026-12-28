"""Per-student monthly AI PDF reports.

Text is written by Google Gemini (GEMINI_API_KEY) grounded strictly in the
student's sheet record + scored prediction + improvement plan. If no key is
configured or the API fails, a structured Arabic template built from the same
real data is used so the feature never breaks.

The PDF accumulates one section per month: cover page + one new page per
monthly report, rendered with reportlab + arabic-reshaper + python-bidi and
Tajawal/Cairo fonts fetched at Docker build (OFL), falling back to
IBM Plex Sans Arabic.

Meta contract (what backend/api/main.py passes per monthly section)
--------------------------------------------------------------------
section = {
  "month": "2026-12", "risk_level": "Low|Medium|High",
  "risk_percent": float, "text": str, "generated_at": iso-str,
  "meta": {
    "subject": str, "G1": number, "G2": number,       # legacy single subject
    "absences": int, "failures": int,
    # NEW, optional — when present (non-empty list) the subject table,
    # executive tiles, progress chart and AI prompt use ALL subjects:
    "subjects": [
      {"subject": "الرياضيات", "grade_percent": 82,
       "prev_grade_percent": 74, "teacher_notes": "تحسّن ملحوظ"},
      ...  # grade_percent/prev_grade_percent are 0-100 percentages;
           # prev_grade_percent and teacher_notes may be omitted/None
    ],
    # NEW, optional — real photo is embedded ONLY when this is truthy
    # (True / 1 / "نعم" / "yes" / "true"); otherwise the avatar is used.
    # May also be passed as identity["photo_consent"]; an explicit
    # meta.photo_consent on the latest section wins over identity.
    "photo_consent": True,
  },
}
identity = {"name": str, "class_name": str, "photo_url": str,
            "photo_consent": bool (optional fallback)}

generate_report_text(student, prediction, plan, month, subjects=..., meta=...)
accepts the same subjects list (or meta dict containing it, or
student["subjects"] / student["meta"]["subjects"]) so the AI prompt can
summarise subjects. Only subject names + percentages reach the prompt —
never the student name and never teacher_notes (free text may name people).

QR verification: payload is
  {VERIFY_BASE_URL or https://student-success-ai-206.pages.dev}/#/verify/<report_number>
VERIFY_BASE_URL may be a bare origin, a ".../#/verify" prefix, or contain a
"{report_number}" placeholder.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from backend.core.arabic import (
    month_label_ar,
    month_short_ar,
    normalize_risk_level,
    risk_label_ar,
    subject_label_ar,
)
from backend.core.config import get_settings

FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
# هوية سند: Tajawal للعناوين/العريض وCairo للنصوص (تُجلب وقت بناء Docker،
# انظر Dockerfile) مع رجوع آمن إلى IBM Plex Sans Arabic عند غيابها.
FONT_REGULAR = FONTS_DIR / "IBMPlexSansArabic-Regular.ttf"
FONT_BOLD = FONTS_DIR / "IBMPlexSansArabic-Bold.ttf"
FONT_CAIRO = FONTS_DIR / "Cairo-Variable.ttf"
FONT_TAJAWAL = FONTS_DIR / "Tajawal-Regular.ttf"
FONT_TAJAWAL_BOLD = FONTS_DIR / "Tajawal-Bold.ttf"


def _body_font_path() -> Path:
    for candidate in (FONT_CAIRO, FONT_TAJAWAL, FONT_REGULAR):
        if candidate.exists():
            return candidate
    return FONT_REGULAR


def _bold_font_path() -> Path:
    for candidate in (FONT_TAJAWAL_BOLD, FONT_BOLD):
        if candidate.exists():
            return candidate
    return FONT_BOLD


# ألوان هوية سند (SANAD)
NAVY = "#102b55"
NAVY_2 = "#16365f"
BLUE = "#2867c7"
TEAL = "#18a6a0"
TEAL_LIGHT = "#2bbdb4"
VIOLET = "#7860d8"
GOLD = "#f3b544"
CANVAS = "#f7f9fc"
BRAND_NAME = "سند"
BRAND_TAGLINE = "سندٌ لكل طالب.. نحو النجاح"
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

# ------------------------------------------------- subjects / consent --

DEFAULT_VERIFY_BASE_URL = "https://student-success-ai-206.pages.dev"

_CONSENT_TRUE = {"نعم", "yes", "true", "1", "موافق", "موافقة"}


def photo_consent_granted(value: Any) -> bool:
    """True only for explicit consent: True / 1 / نعم / yes / true / موافق."""
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _CONSENT_TRUE
    return False


def _to_percent(value: Any) -> float | None:
    try:
        number = float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    return round(min(max(number, 0.0), 100.0), 1)


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.0f}%" if float(value).is_integer() else f"{value:.1f}%"


def normalize_subjects(raw: Any) -> list[dict[str, Any]]:
    """Normalise meta.subjects to [{subject, grade_percent,
    prev_grade_percent, teacher_notes}]; drops rows without a subject name
    or a numeric grade_percent. Returns [] for missing/invalid input."""
    if not isinstance(raw, (list, tuple)):
        return []
    subjects: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("subject") or item.get("name") or item.get("المادة") or "").strip()
        grade = _to_percent(
            item.get("grade_percent", item.get("grade", item.get("percent")))
        )
        if not name or grade is None:
            continue
        prev = _to_percent(
            item.get("prev_grade_percent",
                     item.get("prev_grade", item.get("previous_grade_percent")))
        )
        notes = str(item.get("teacher_notes") or item.get("notes") or "").strip()
        subjects.append({
            "subject": name,
            "grade_percent": grade,
            "prev_grade_percent": prev,
            "teacher_notes": notes,
            "delta_percent": round(grade - prev, 1) if prev is not None else None,
        })
    return subjects


def subjects_summary(subjects: list[dict[str, Any]]) -> dict[str, Any]:
    """Name-free summary for the AI prompt / tiles: percentages only,
    teacher_notes deliberately excluded (free text may contain names)."""
    if not subjects:
        return {}
    strongest = max(subjects, key=lambda s: s["grade_percent"])
    needs = min(subjects, key=lambda s: s["grade_percent"])
    prevs = [s["prev_grade_percent"] for s in subjects
             if s["prev_grade_percent"] is not None]
    return {
        "subjects": [
            {"subject": s["subject"], "grade_percent": s["grade_percent"],
             "prev_grade_percent": s["prev_grade_percent"],
             "delta_percent": s["delta_percent"]}
            for s in subjects
        ],
        "average_percent": round(
            sum(s["grade_percent"] for s in subjects) / len(subjects), 1),
        "prev_average_percent": round(sum(prevs) / len(prevs), 1) if prevs else None,
        "strongest_subject": strongest["subject"],
        "strongest_percent": strongest["grade_percent"],
        "needs_support_subject": needs["subject"],
        "needs_support_percent": needs["grade_percent"],
    }


def _extract_subjects(
    student: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    subjects: Any = None,
) -> list[dict[str, Any]]:
    for candidate in (
        subjects,
        (meta or {}).get("subjects"),
        (student or {}).get("subjects"),
        ((student or {}).get("meta") or {}).get("subjects")
        if isinstance((student or {}).get("meta"), dict) else None,
    ):
        normalized = normalize_subjects(candidate)
        if normalized:
            return normalized
    return []


def verify_url(report_no: str) -> str:
    """QR payload: {VERIFY_BASE_URL}/#/verify/<report_number>."""
    base = (
        os.environ.get("VERIFY_BASE_URL", "").strip()
        or str(getattr(get_settings(), "VERIFY_BASE_URL", "") or "").strip()
        or DEFAULT_VERIFY_BASE_URL
    )
    if "{report_number}" in base:
        return base.replace("{report_number}", report_no)
    base = base.rstrip("/")
    if base.endswith("/#/verify") or base.endswith("/verify"):
        return f"{base}/{report_no}"
    return f"{base}/#/verify/{report_no}"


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


def _gemini_prompt(
    student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any],
    month: str, subjects: list[dict[str, Any]] | None = None,
) -> str:
    facts = _student_facts(student, prediction)
    summary = subjects_summary(subjects or _extract_subjects(student))
    subjects_block = ""
    if summary:
        subjects_block = (
            "\n\nملخص المواد (نسب مئوية فقط، دون أسماء أشخاص):\n"
            + json.dumps(summary, ensure_ascii=False)
            + "\nقارن كل مادة بالشهر السابق عند توفر prev_grade_percent، واذكر أقوى مادة "
              "(strongest_subject) والمادة الأكثر احتياجًا للدعم (needs_support_subject) "
              "في ملخص الحالة ونقاط القوة، ووجّه خطة التدخل أساسًا للمادة الأضعف."
        )
    return (
        "أنت أخصائي تربوي في نظام سند لنجاح الطلاب والإنذار المبكر تكتب تقرير متابعة شهري رسمي عن طالب "
        f"لشهر {month_label_ar(month)}. اكتب بالعربية الفصحى المهنية، وبأسلوب داعم غير وصمي.\n"
        "قواعد صارمة:\n"
        "- استخدم فقط البيانات المعطاة أدناه؛ لا تخترع أي معلومة أو رقم أو حدث.\n"
        "- الطالب معروف بمعرّف مجهّل فقط؛ لا تذكر أي اسم.\n"
        "- درجة الخطورة مؤشر إنذار مبكر احتمالي مساند للقرار التربوي وليست حكمًا نهائيًا؛ اذكر ذلك صراحة في ملخص الحالة.\n"
        "- لا تذكر أي عادات أو سلوكيات غير موجودة في البيانات.\n"
        "اكتب التقرير بهذه الأقسام بالضبط، كل عنوان في سطر مستقل يبدأ بـ ## ثم فقرة أو نقاط قصيرة:\n"
        + "\n".join(f"## {s}" for s in REPORT_SECTIONS)
        + "\n\nبيانات الطالب والمؤشرات:\n"
        + json.dumps(facts, ensure_ascii=False)
        + subjects_block
        + "\n\nخطة التحسين المقترحة من النظام:\n"
        + json.dumps(plan, ensure_ascii=False)[:4000]
    )


def _call_gemini(prompt: str) -> str | None:
    settings = get_settings()
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        return None
    configured = settings.GEMINI_MODEL.strip() or "gemini-3.5-flash-lite"
    models = [m for m in [configured, "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-flash-latest"] if not m.startswith("gemini-2.")]
    response = None
    try:
        with httpx.Client(timeout=45.0) as client:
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
                _record_ai_error(f"http_{response.status_code}", model)
        if response is None or response.status_code >= 400:
            return None
        data = response.json()
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        if text:
            _record_ai_success(model)
        return text or None
    except Exception as exc:  # category only; never log key/prompt/body
        _record_ai_error(type(exc).__name__, configured)
        return None


def _fallback_text(
    student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any],
    month: str, subjects: list[dict[str, Any]] | None = None,
) -> str:
    facts = _student_facts(student, prediction)
    summary = subjects_summary(subjects or _extract_subjects(student))
    subjects_line = ""
    if summary:
        subjects_line = (
            f" المعدل العام للمواد {_fmt_pct(summary['average_percent'])}"
            + (f" مقابل {_fmt_pct(summary['prev_average_percent'])} الشهر السابق"
               if summary["prev_average_percent"] is not None else "")
            + f"؛ أقوى مادة {summary['strongest_subject']} "
              f"({_fmt_pct(summary['strongest_percent'])})، والمادة الأكثر احتياجًا "
              f"للدعم {summary['needs_support_subject']} "
              f"({_fmt_pct(summary['needs_support_percent'])})."
        )
    level = normalize_risk_level(prediction.get("risk_level", ""))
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
        f"يتناول هذا التقرير حالة الطالب {facts.get('student_id')} في مادة {subject_label_ar(facts.get('subject'))} "
        f"لشهر {month_label_ar(month)}. درجة خطورة التعثر التقديرية {percent}% (مستوى {risk_label_ar(level)})."
        f"{subjects_line} "
        "هذا المؤشر أداة إنذار مبكر احتمالية مساندة للقرار التربوي وليس حكمًا نهائيًا على الطالب.\n"
        f"## تحليل عوامل الخطر\nأبرز العوامل المؤثرة في المؤشر: {drivers}. "
        f"درجة الفترة الأولى = {facts.get('G1', '—')}، وعدد مرات الغياب {facts.get('absences', '—')}، "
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
    student: dict[str, Any], prediction: dict[str, Any], plan: dict[str, Any], month: str,
    subjects: Any = None, meta: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Return (report_text, ai_used).

    Pass the month's subjects either as subjects=[...] (meta.subjects shape),
    meta={... "subjects": [...]}, or embedded in student["subjects"] /
    student["meta"]["subjects"]; the prompt then includes a name-free
    subjects summary (percentages + strongest / needs-support)."""
    normalized = _extract_subjects(student, meta=meta, subjects=subjects)
    text = _call_gemini(_gemini_prompt(student, prediction, plan, month, normalized))
    if text:
        return text, True
    return _fallback_text(student, prediction, plan, month, normalized), False


# ------------------------------------------------------------- AI status --

_AI_STATUS: dict[str, Any] = {
    "last_success_at": None,
    "last_error_category": None,
    "last_error_model": None,
    "last_error_at": None,
}


def _record_ai_success(model: str) -> None:
    _AI_STATUS["last_success_at"] = datetime.now(timezone.utc).isoformat()
    _AI_STATUS["last_success_model"] = model


def _record_ai_error(category: str, model: str) -> None:
    _AI_STATUS["last_error_category"] = category
    _AI_STATUS["last_error_model"] = model
    _AI_STATUS["last_error_at"] = datetime.now(timezone.utc).isoformat()


def ai_status() -> dict[str, Any]:
    """Diagnostic for /reports/ai-status. Never includes the API key."""
    settings = get_settings()
    return {
        "gemini_key_configured": bool(settings.GEMINI_API_KEY.strip()),
        "configured_model": settings.GEMINI_MODEL.strip() or "gemini-3.5-flash-lite",
        "fallback_models": ["gemini-3.6-flash", "gemini-flash-latest"],
        **_AI_STATUS,
    }


# ------------------------------------------------------- identity / QR --

def report_number(student_id: str, month: str) -> str:
    """Unique, non-sequential report number, e.g. SND-202612-STU1001-4821.

    New reports carry the سند (SND) prefix; verification also accepts the
    legacy RSA prefix of reports issued before the rebrand (same suffix).
    """
    digest = hashlib.sha256(f"{student_id}|{month}".encode()).hexdigest()
    suffix = int(digest[:8], 16) % 9000 + 1000
    return f"SND-{month.replace('-', '')}-{student_id.replace('-', '')}-{suffix}"


def _initials(name: str, student_id: str) -> str:
    words = [w for w in re.split(r"\s+", (name or "").strip()) if w]
    if words:
        return "".join(w[0] for w in words[:2])
    return student_id.replace("STU-", "")[:2] or "ط"


def make_avatar_png(name: str, student_id: str, size: int = 480) -> bytes:
    """Professional illustrated avatar: brand gradient, subtle pattern,
    Arabic initials. Deterministic per student; no real photo needed."""
    from PIL import Image, ImageDraw, ImageFont

    digest = hashlib.sha256(student_id.encode()).digest()
    palettes = [((16, 43, 85), (24, 166, 160)), ((22, 54, 95), (120, 96, 216)),
                ((16, 43, 85), (40, 103, 199)), ((29, 68, 115), (24, 166, 160))]
    top, bottom = palettes[digest[0] % len(palettes)]
    img = Image.new("RGB", (size, size), top)
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(size):
        ratio = y / size
        draw.line([(0, y), (size, y)], fill=tuple(
            int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3)))
    # subtle diagonal pattern + soft circles
    for offset in range(-size, size, 64):
        draw.line([(offset, size), (offset + size, 0)], fill=(255, 255, 255, 14), width=10)
    draw.ellipse([size * 0.62, -size * 0.18, size * 1.18, size * 0.38], fill=(255, 255, 255, 26))
    draw.ellipse([-size * 0.2, size * 0.68, size * 0.3, size * 1.18], fill=(255, 255, 255, 20))
    # head/shoulders silhouette
    cx = size / 2
    draw.ellipse([cx - size * 0.16, size * 0.30, cx + size * 0.16, size * 0.62],
                 fill=(255, 255, 255, 235))
    draw.pieslice([cx - size * 0.30, size * 0.58, cx + size * 0.30, size * 1.12],
                  start=180, end=360, fill=(255, 255, 255, 235))
    initials = _initials(name, student_id)
    try:
        font = ImageFont.truetype(str(_bold_font_path()), int(size * 0.17))
    except Exception:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), initials, font=font)
    draw.text(((size - (bbox[2] - bbox[0])) / 2 - bbox[0],
               size * 0.06 - bbox[1]), initials, font=font, fill=(255, 255, 255, 255))
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def fetch_photo_png(url: str) -> bytes | None:
    """Fetch a student photo only from Google Drive / googleusercontent
    over HTTPS (SSRF guard), size-capped, image-magic validated."""
    from urllib.parse import urlparse

    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        host == "drive.google.com" or host.endswith(".googleusercontent.com")
    ):
        return None
    fetch_url = url
    match = re.search(r"/file/d/([A-Za-z0-9_-]+)", url)
    if match:
        fetch_url = f"https://drive.google.com/uc?export=download&id={match.group(1)}"
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            response = client.get(fetch_url)
        content = response.content
        if response.status_code >= 400 or len(content) > 3 * 1024 * 1024:
            return None
        if content[:8] == b"\x89PNG\r\n\x1a\n" or content[:3] == b"\xff\xd8\xff":
            return content
    except Exception:
        return None
    return None


def student_photo_png(identity: dict[str, Any] | None, student_id: str) -> bytes:
    """Real photo ONLY with explicit consent (identity["photo_consent"] is
    True/1/نعم/yes/true); in every other case — no consent key, لا, False,
    empty — the illustrated avatar is used and the photo URL is not fetched."""
    identity = identity or {}
    photo_url = str(identity.get("photo_url") or "").strip()
    if photo_url and photo_consent_granted(identity.get("photo_consent")):
        fetched = fetch_photo_png(photo_url)
        if fetched:
            return fetched
    return make_avatar_png(str(identity.get("name") or ""), student_id)


def make_qr_png(payload: str, size: int = 360) -> bytes:
    import qrcode

    qr = qrcode.QRCode(border=1, box_size=10)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color=NAVY, back_color="white").convert("RGB")
    img = img.resize((size, size))
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def generate_class_summary(stats: dict[str, Any], month: str) -> tuple[str, bool]:
    """Gemini executive class summary from aggregate stats only (no names)."""
    prompt = (
        "أنت مستشار تربوي في نظام سند لنجاح الطلاب والإنذار المبكر. اكتب ملخصًا تنفيذيًا شهريًا موجزًا "
        f"لشهر {month_label_ar(month)} بالعربية المهنية اعتمادًا فقط على الإحصاءات المجمعة التالية، "
        "دون اختراع أرقام ودون أسماء. الأقسام: ## الصورة العامة، ## أبرز المخاطر، "
        "## توصيات الشهر القادم.\n" + json.dumps(stats, ensure_ascii=False)
    )
    text = _call_gemini(prompt)
    if text:
        return text, True
    total = stats.get("total_students", 0)
    high = stats.get("high_risk_count", 0)
    avg = stats.get("avg_risk_percent", 0)
    return (
        "## الصورة العامة\n"
        f"شمل التقييم {total} طالبًا في شهر {month_label_ar(month)}، بمتوسط نسبة خطورة {avg}%.\n"
        "## أبرز المخاطر\n"
        f"عدد الطلاب في مستوى الخطورة العالية {high} طالبًا ويحتاجون متابعة فردية.\n"
        "## توصيات الشهر القادم\n"
        "مراجعة خطط التدخل للطلاب عاليي الخطورة أسبوعيًا، ومتابعة الحضور والدرجات، "
        "وإعادة القياس نهاية الشهر لمقارنة التقدم."
    ), False



# ------------------------------------------- structured AI / data quality --

STRUCTURED_KEYS = [
    "risk_summary", "evidence", "areas_of_concern", "improvement_goals",
    "recommended_actions", "success_metrics", "missing_data", "confidence",
]


def _structured_fallback(stats: dict[str, Any], month: str) -> dict[str, Any]:
    total = stats.get("total_students", 0)
    high = stats.get("high_risk_count", 0)
    medium = stats.get("medium_risk_count", 0)
    avg = stats.get("avg_risk_percent", 0)
    return {
        "risk_summary": (
            f"شمل تقييم شهر {month_label_ar(month)} عدد {total} طالبًا بمتوسط نسبة خطورة {avg}%، "
            f"منهم {high} بخطورة عالية و{medium} بخطورة متوسطة."
        ),
        "evidence": [
            f"متوسط درجة الفترة الأولى = {stats.get('avg_G1', '—')}",
            f"متوسط الغياب = {stats.get('avg_absences', '—')}",
            f"خطورة عالية: {high} · متوسطة: {medium} · منخفضة: {stats.get('low_risk_count', 0)}",
        ],
        "areas_of_concern": [
            "الطلاب عاليو الخطورة يحتاجون متابعة فردية أسبوعية",
            "الغياب المتكرر مرتبط بارتفاع مؤشر التعثر",
        ],
        "improvement_goals": [
            "خفض عدد الطلاب عاليي الخطورة خلال 30 يومًا",
            "رفع متوسط درجة الفترة الأولى عبر دعم موجّه في المادة الأضعف",
            "خفض متوسط الغياب بمتابعة أسرية أسبوعية",
        ],
        "recommended_actions": [
            "مراجعة خطط التدخل للطلاب عاليي الخطورة خلال 48 ساعة",
            "جلسات دعم أسبوعية وقياس تقدم قصير",
            "تواصل مع أولياء الأمور عند ملاحظة تراجع",
        ],
        "success_metrics": [
            "إعادة قياس نسبة الخطورة نهاية الشهر",
            "مقارنة درجة الفترة الثانية بالأولى وعدد أيام الغياب",
        ],
        "missing_data": [] if stats.get("has_G2") else ["درجات الفترة الثانية غير متاحة في الوضع المبكر"],
        "confidence": "متوسطة — قالب احتياطي من إحصاءات مجمعة",
    }


def generate_structured_class_summary(
    stats: dict[str, Any], month: str
) -> tuple[dict[str, Any], bool]:
    """Gemini structured JSON summary (proposal keys) with strict fallback.

    Aggregate stats only — never student names/photos. Rules from proposal:
    no invented data, correlation != causation, no medical/psych diagnosis,
    state missing data, no final decision, human-approved recommendations.
    """
    prompt = (
        "أنت محلل بيانات تربوي في نظام سند لنجاح الطلاب والإنذار المبكر. "
        f"حلّل إحصاءات شهر {month_label_ar(month)} المجمعة فقط وأعد JSON صالحًا فقط دون أي نص خارجه، "
        "بالمفاتيح التالية بالضبط: risk_summary (نص)، evidence (قائمة نصوص)، "
        "areas_of_concern (قائمة)، improvement_goals (قائمة، 3 أهداف قابلة للقياس في 30 يومًا)، "
        "recommended_actions (قائمة)، success_metrics (قائمة)، missing_data (قائمة)، "
        "confidence (نص). قواعد: لا تخترع بيانات؛ الارتباط ليس سببية؛ لا تشخيص طبي أو نفسي؛ "
        "اذكر البيانات المفقودة؛ لا قرار نهائي عن أي طالب؛ التوصيات قابلة للمراجعة والاعتماد البشري.\n"
        + json.dumps(stats, ensure_ascii=False)
    )
    text = _call_gemini(prompt)
    if text:
        try:
            cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
            data = json.loads(cleaned)
            if isinstance(data, dict) and data.get("risk_summary"):
                structured = {}
                for key in STRUCTURED_KEYS:
                    value = data.get(key)
                    if key in ("risk_summary", "confidence"):
                        structured[key] = str(value or "")
                    else:
                        structured[key] = [str(v) for v in value] if isinstance(value, list) else []
                if not structured["confidence"]:
                    structured["confidence"] = "متوسطة"
                return structured, True
        except Exception:
            pass
    return _structured_fallback(stats, month), False


def early_decline_items(scored_rows: list[dict[str, Any]], limit: int = 25) -> list[dict[str, Any]]:
    """Students whose grade dropped G1->G2 (honest: only when G2 exists)."""
    items = []
    for row in scored_rows:
        g1, g2 = row.get("G1"), row.get("G2")
        try:
            g1f, g2f = float(g1), float(g2)
        except (TypeError, ValueError):
            continue
        if g2f < g1f:
            items.append({
                "student_id": str(row.get("student_id", "")),
                "G1": g1f, "G2": g2f,
                "drop_points": round(g1f - g2f, 1),
                "risk_percent": float(row.get("risk_percent") or 0),
                "risk_level": str(row.get("risk_level", "")),
            })
    items.sort(key=lambda x: x["drop_points"], reverse=True)
    return items[:limit]


ESSENTIAL_FIELDS = ["student_id", "subject", "G1", "absences", "failures", "studytime"]
_FIELD_LABELS_AR = {
    "student_id": "معرّف الطالب", "subject": "المادة",
    "G1": "درجة الفترة الأولى", "G2": "درجة الفترة الثانية",
    "absences": "عدد أيام الغياب", "failures": "مرات الرسوب السابق",
    "studytime": "ساعات المذاكرة الأسبوعية", "age": "عمر الطالب",
}


def data_quality_report(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Data-quality monitor: missing grades, duplicates, conflicts, invalid
    values — review requested before AI analysis (proposal). IDs only."""
    issues: list[dict[str, Any]] = []
    counts = {"missing_fields": 0, "duplicates": 0, "conflicts": 0, "invalid_values": 0}
    seen: dict[str, dict[str, Any]] = {}
    for record in records:
        sid = str(record.get("student_id") or "").strip() or "(بدون معرّف)"
        for field in ESSENTIAL_FIELDS:
            if record.get(field) in (None, ""):
                counts["missing_fields"] += 1
                issues.append({"student_id": sid, "issue": "missing_field",
                               "detail_ar": f"حقل {_FIELD_LABELS_AR.get(field, field)} مفقود"})
        for field, lo, hi in (("G1", 0, 20), ("G2", 0, 20), ("absences", 0, 93),
                              ("failures", 0, 4), ("studytime", 1, 4), ("age", 5, 30)):
            value = record.get(field)
            if value in (None, ""):
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                counts["invalid_values"] += 1
                issues.append({"student_id": sid, "issue": "invalid_value",
                               "detail_ar": f"قيمة {_FIELD_LABELS_AR.get(field, field)} غير رقمية: {value}"})
                continue
            if number < lo or number > hi:
                counts["invalid_values"] += 1
                issues.append({"student_id": sid, "issue": "invalid_value",
                               "detail_ar": f"قيمة {_FIELD_LABELS_AR.get(field, field)}={number} خارج النطاق {lo}–{hi}"})
        if sid in seen:
            counts["duplicates"] += 1
            issues.append({"student_id": sid, "issue": "duplicate",
                           "detail_ar": "معرّف طالب مكرر في جدول البيانات"})
            previous = seen[sid]
            for field in ("subject", "G1", "absences"):
                if str(previous.get(field)) != str(record.get(field)):
                    counts["conflicts"] += 1
                    issues.append({"student_id": sid, "issue": "conflict",
                                   "detail_ar": f"تعارض في {_FIELD_LABELS_AR.get(field, field)} بين سجلين لنفس الطالب"})
        else:
            seen[sid] = record
    total_issues = sum(counts.values())
    summary = (
        f"فُحص {len(records)} سجلًا: {counts['missing_fields']} حقلًا مفقودًا، "
        f"{counts['duplicates']} تكرارًا، {counts['conflicts']} تعارضًا، "
        f"{counts['invalid_values']} قيمة غير صالحة. "
        + ("يُنصح بمراجعة هذه السجلات قبل تحليل الذكاء الاصطناعي."
           if total_issues else "لا مشكلات — البيانات جاهزة للتحليل.")
    )
    return {
        "total_records": len(records),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "counts": counts,
        "issues": issues[:200],
        "summary_ar": summary,
    }


# ------------------------------------------------------------------- PDF --


_RESHAPER = None

# Cairo (body) and Tajawal-Bold (headings) have no glyphs for arrows,
# Greek Δ/β, emoji or most symbols — reportlab renders .notdef boxes.
# Verified against both fonts' cmaps (2026-12-28): supported non-Arabic
# symbols are only the set below. Every PDF string passes _shape, so
# sanitising here also covers dynamic text (Gemini output, teacher
# notes, sheet driver strings) that no source fix can enumerate.
_PDF_SYMBOL_REPLACEMENTS = {
    "↑": "يرفع المؤشر ",
    "↓": "يخفض المؤشر ",
    "←": "،",
    "→": "إلى",
    "↔": "مقابل",
    "▲": "يرتفع",
    "▼": "ينخفض",
    "Δ": "الفرق ",
    "β": "بيتا ",
    "✓": "تم",
    "✔": "تم",
    "⚠": "تنبيه:",
    "：": ":",
    "🔴": "",
    "🟡": "",
    "🟢": "",
    "★": "",
    "☆": "",
    "●": "",
    "○": "",
    "■": "",
    "□": "",
}
_PDF_SUPPORTED_SYMBOLS = set(
    "¡¢£¤¥¦§¨©ª«¬®¯°±²³´µ¶·¸¹º»¼½¾¿×÷"
    "–—‘’‚“”„†‡•…‰‹›⁄€™Ω∂∆∏∑−√∞∫≈≠≤≥٪"
)


def _sanitize_pdf_text(text: str) -> str:
    """Replace/drop characters Cairo+Tajawal cannot render (boxes)."""
    out = []
    for ch in str(text):
        if ch in _PDF_SYMBOL_REPLACEMENTS:
            out.append(_PDF_SYMBOL_REPLACEMENTS[ch])
        elif (
            ord(ch) < 128
            or 0x0600 <= ord(ch) <= 0x06FF  # Arabic
            or 0x00C0 <= ord(ch) <= 0x00FF  # Latin-1 letters
            or ch in _PDF_SUPPORTED_SYMBOLS
        ):
            out.append(ch)
        else:  # emoji / unsupported symbol from dynamic text
            out.append(" ")
    return " ".join("".join(out).split()) if "\n" not in str(text) else "".join(out)


def _shape(text: str) -> str:
    # Cairo/Tajawal ship no isolated presentation-form glyphs (U+FE80…),
    # which arabic-reshaper emits by default at word ends — reportlab then
    # renders .notdef boxes. Emit the base letter instead of the isolated
    # form; both brand fonts (and Plex) cover the base codepoints.
    global _RESHAPER
    if _RESHAPER is None:
        import arabic_reshaper

        _RESHAPER = arabic_reshaper.ArabicReshaper(
            configuration={"use_unshaped_instead_of_isolated": True}
        )
    from bidi.algorithm import get_display

    return get_display(_RESHAPER.reshape(_sanitize_pdf_text(text)))


def _pil_text(text: str) -> str:
    """Arabic for PIL drawing: Pillow+raqm shapes text itself, so pass it
    raw there; without raqm, pre-shape with reshaper/bidi."""
    try:
        from PIL import features

        if features.check("raqm"):
            return _sanitize_pdf_text(text)
    except Exception:
        pass
    return _shape(text)


def _register_fonts() -> tuple[str, str]:
    """(body, bold) font names: Cairo body + Tajawal bold when the Docker
    build fetched them, else Tajawal, else IBM Plex Sans Arabic. Each
    candidate is tried in isolation so a missing/variable font file can
    never break report rendering."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    registered = pdfmetrics.getRegisteredFontNames()

    def _try(name: str, path: Path) -> str | None:
        if name in registered:
            return name
        if not path.exists():
            return None
        try:
            pdfmetrics.registerFont(TTFont(name, str(path)))
            return name
        except Exception:
            return None

    body = (_try("Cairo", FONT_CAIRO) or _try("Tajawal", FONT_TAJAWAL)
            or _try("PlexArabic", FONT_REGULAR))
    bold = (_try("Tajawal-Bold", FONT_TAJAWAL_BOLD)
            or _try("PlexArabic-Bold", FONT_BOLD))
    if body is None or bold is None:  # fonts dir empty: last-resort builtin
        return body or "Helvetica", bold or "Helvetica-Bold"
    return body, bold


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



def _sanad_logo_png(size: int = 480) -> bytes:
    """سند logo mark drawn with PIL (same geometry as frontend logo.svg):
    open book cradled by a gold supporting arc, violet beam, gold star,
    on a navy rounded square. No external image dependency."""
    import math

    from PIL import Image, ImageDraw

    navy, navy2 = (16, 43, 85), (22, 54, 95)
    blue, teal, violet, gold = (40, 103, 199), (24, 166, 160), (120, 96, 216), (243, 181, 68)
    S = 1024
    k = S / 512

    def P(x, y):
        return (x * k, y * k)

    def bez(p0, p1, p2, p3, n=40):
        pts = []
        for i in range(n + 1):
            t, u = i / n, 1 - i / n
            pts.append((u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
                        u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1]))
        return pts

    def quad(p0, p1, p2, n=60):
        pts = []
        for i in range(n + 1):
            t, u = i / n, 1 - i / n
            pts.append((u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0],
                        u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1]))
        return pts

    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        r = y / S
        gd.line([(0, y), (S, y)],
                fill=tuple(int(navy2[i] + (navy[i] - navy2[i]) * r) for i in range(3)) + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [16 * k, 16 * k, 496 * k, 496 * k], radius=112 * k, fill=255)
    img.paste(grad, (0, 0), mask)

    mark = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    m = ImageDraw.Draw(mark, "RGBA")
    m.ellipse([252 * k, -52 * k, 564 * k, 260 * k], fill=violet + (51,))
    m.ellipse([-54 * k, 300 * k, 222 * k, 576 * k], fill=teal + (46,))
    m.polygon([P(256, 198), P(194, 322), P(318, 322)], fill=violet + (115,))
    left = (bez(P(256, 300), P(212, 270), P(162, 262), P(112, 276)) + [P(112, 392)]
            + bez(P(112, 392), P(162, 378), P(212, 386), P(256, 416)))
    right = (bez(P(256, 300), P(300, 270), P(350, 262), P(400, 276)) + [P(400, 392)]
             + bez(P(400, 392), P(350, 378), P(300, 386), P(256, 416)))
    m.polygon(left, fill=(255, 255, 255, 255))
    m.polygon(right, fill=(215, 230, 248, 255))
    m.line([P(256, 300), P(256, 416)], fill=navy + (255,), width=int(10 * k))
    for pts in [((142, 312), (178, 302), (210, 306), (236, 320)),
                ((276, 320), (302, 306), (334, 302), (370, 312))]:
        m.line(bez(*[P(*pt) for pt in pts]), fill=teal + (255,),
               width=int(13 * k), joint="curve")
    for pts in [((142, 344), (178, 334), (210, 338), (236, 352)),
                ((276, 352), (302, 338), (334, 334), (370, 344))]:
        m.line(bez(*[P(*pt) for pt in pts]), fill=blue + (166,),
               width=int(13 * k), joint="curve")
    m.line(quad(P(92, 418), P(256, 502), P(420, 418)), fill=gold + (255,),
           width=int(30 * k), joint="curve")
    for cx, cy in [(92, 418), (420, 418)]:
        m.ellipse([(cx - 15) * k, (cy - 15) * k, (cx + 15) * k, (cy + 15) * k],
                  fill=gold + (255,))
    star = []
    for i in range(10):
        rad = 64 if i % 2 == 0 else 26
        ang = -math.pi / 2 + i * math.pi / 5
        star.append(P(256 + rad * math.cos(ang), 148 + rad * math.sin(ang)))
    m.polygon(star, fill=gold + (255,))

    img.paste(Image.alpha_composite(img, mark), (0, 0), mask)
    img = img.resize((size, size), Image.LANCZOS)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def _section_avg_pct(section: dict[str, Any] | None) -> float | None:
    """Average grade % for a month: mean of meta.subjects when present,
    else legacy G1/G2 (each /20) mean."""
    meta = (section or {}).get("meta") or {}
    subjects = normalize_subjects(meta.get("subjects"))
    if subjects:
        return round(sum(s["grade_percent"] for s in subjects) / len(subjects), 1)
    grades = []
    for key in ("G1", "G2"):
        try:
            if meta.get(key) not in (None, ""):
                grades.append(float(meta[key]))
        except (TypeError, ValueError):
            pass
    if grades:
        return round(sum(grades) / len(grades) / 20 * 100, 1)
    return None


def _progress_chart_png(sections: list[dict[str, Any]], width: int = 1200, height: int = 420) -> bytes | None:
    """Line chart of average grade % (subjects, else G1/G2) and risk %."""
    points = []
    for s in sections:
        avg = _section_avg_pct(s)
        if avg is not None:
            points.append((str(s.get("month", "")), avg,
                           float(s.get("risk_percent") or 0)))
    if len(points) < 2:
        return None
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    pad_l, pad_r, pad_t, pad_b = 70, 90, 40, 60
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b
    try:
        font = ImageFont.truetype(str(_body_font_path()), 26)
        font_b = ImageFont.truetype(str(_bold_font_path()), 28)
    except Exception:
        font = font_b = ImageFont.load_default()
    for v in (0, 25, 50, 75, 100):
        y = pad_t + plot_h - v / 100 * plot_h
        draw.line([(pad_l, y), (width - pad_r, y)], fill=(229, 234, 241), width=2)
        draw.text((12, y - 14), f"{v}%", font=font, fill=(100, 116, 139))

    def coords(index: int, value: float) -> tuple[float, float]:
        x = pad_l + index * plot_w / max(len(points) - 1, 1)
        y = pad_t + plot_h - value / 100 * plot_h
        return x, y

    for series_idx, color in ((1, (24, 166, 160)), (2, (220, 38, 38))):
        pts = [coords(i, p[series_idx]) for i, p in enumerate(points)]
        draw.line(pts, fill=color, width=6, joint="curve")
        for (x, y), p in zip(pts, points):
            draw.ellipse([x - 10, y - 10, x + 10, y + 10], fill=(16, 43, 85),
                         outline=(255, 255, 255), width=3)
            label = f"{p[series_idx]:.0f}%"
            draw.text((x - 26, y - 46), label, font=font_b, fill=(16, 43, 85))
    for i, p in enumerate(points):
        x, _ = coords(i, 0)
        label = _pil_text(month_short_ar(p[0]))
        bbox = draw.textbbox((0, 0), label, font=font)
        draw.text((x - (bbox[2] - bbox[0]) / 2, height - 48), label,
                  font=font, fill=(100, 116, 139))
    draw.rectangle([pad_l, 6, pad_l + 26, 22], fill=(24, 166, 160))
    draw.text((pad_l + 36, 2), _pil_text("المعدل العام"), font=font, fill=(23, 32, 51))
    draw.rectangle([pad_l + 230, 6, pad_l + 256, 22], fill=(220, 38, 38))
    draw.text((pad_l + 266, 2), _pil_text("نسبة الخطورة"), font=font, fill=(23, 32, 51))
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def render_student_pdf(
    student_id: str,
    monthly_sections: list[dict[str, Any]],
    identity: dict[str, Any] | None = None,
    pdf_url: str = "",
) -> bytes:
    """Cover (photo/avatar + QR + report number) + one page per month."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Image as RLImage,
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
    identity = identity or {}
    student_name = str(identity.get("name") or "").strip()
    class_name = str(identity.get("class_name") or "").strip()
    latest_month = str(sections[-1].get("month", "")) if sections else generated[:7]
    latest_report_no = report_number(student_id, latest_month)
    # Photo consent: explicit meta.photo_consent on the latest section wins
    # over identity["photo_consent"]; absent/false -> avatar, never fetched.
    latest_meta = (sections[-1].get("meta") or {}) if sections else {}
    if "photo_consent" in latest_meta:
        identity = {**identity, "photo_consent": latest_meta.get("photo_consent")}
    photo_png = student_photo_png(identity, student_id)
    # QR always verifies the report (pdf_url kept for call-site compat only).
    _ = pdf_url
    verify_payload = verify_url(latest_report_no)
    qr_png = make_qr_png(verify_payload)

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(NAVY))
        canvas.rect(0, 0, A4[0], 14 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont(font, 8)
        canvas.drawCentredString(
            A4[0] / 2, 8 * mm,
            _shape(f"سند — نظام نجاح الطلاب والإنذار المبكر | تقرير سري | {latest_report_no} | {generated}"),
        )
        canvas.setFont(font, 8)
        canvas.drawCentredString(A4[0] / 2, 3.8 * mm, _shape(f"صفحة {doc.page}"))
        canvas.restoreState()

    title_style = ParagraphStyle("title", fontName=font_bold, fontSize=24, leading=32,
                                 textColor=colors.white, alignment=TA_CENTER)
    subtitle_style = ParagraphStyle("subtitle", fontName=font, fontSize=13, leading=19,
                                    textColor=colors.HexColor("#c9edea"), alignment=TA_CENTER)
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

    # Cover: navy banner, سند brand top-right, سند logo top-left,
    # big white title, month/semester line,
    # student photo bottom-right, name/grade/unique number, white QR square
    # bottom-left + report number, teal bottom line, confidential strip.
    cap_png = _sanad_logo_png()
    banner_top = Table(
        [[Paragraph(_shape("سند — نظام نجاح الطلاب والإنذار المبكر بالذكاء الاصطناعي"),
                    ParagraphStyle("bannerTop", fontName=font_bold, fontSize=13, leading=18,
                                   textColor=colors.white, alignment=TA_RIGHT)),
          RLImage(io.BytesIO(cap_png), width=18 * mm, height=18 * mm)]],
        colWidths=[146 * mm, 24 * mm],
    )
    banner_top.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, 0), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (0, 0), 14),
    ]))
    banner_title = Table(
        [[Paragraph(_shape("تقرير شهري عن أداء الطالب وتقدمه"), title_style)],
         [Paragraph(_shape(f"شهر {month_label_ar(latest_month)} | الفصل الدراسي الأول"), subtitle_style)]],
        colWidths=[170 * mm],
    )
    banner_title.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY)),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, -1), (-1, -1), 18),
        ("LINEBELOW", (0, -1), (-1, -1), 2.5, colors.HexColor(TEAL_LIGHT)),
    ]))
    story += [Spacer(1, 10 * mm), banner_top, banner_title, Spacer(1, 8 * mm)]
    identity_rows = [
        [RLImage(io.BytesIO(photo_png), width=36 * mm, height=36 * mm),
         Paragraph("<br/>".join(_shape(line) for line in (
             f"الاسم: {student_name or '—'}",
             f"الفصل: {class_name or '—'}",
             f"الرقم المميز: {student_id}",
             f"رقم التقرير: {latest_report_no}")), body),
         RLImage(io.BytesIO(qr_png), width=32 * mm, height=32 * mm)],
        ["", Paragraph(_shape("امسح رمز QR للتحقق من أصالة التقرير"), cell),
         Paragraph(_shape(latest_report_no), cell)],
    ]
    identity_table = Table(identity_rows, colWidths=[42 * mm, 84 * mm, 44 * mm])
    identity_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(CANVAS)),
        ("BACKGROUND", (2, 0), (2, 0), colors.white),
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#d8e2ec")),
        ("BOX", (2, 0), (2, 0), 0.7, colors.HexColor("#d8e2ec")),
        ("LINEBELOW", (0, -1), (-1, -1), 2.5, colors.HexColor(TEAL)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, 0), "CENTER"),
        ("ALIGN", (2, 0), (2, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    confidential = Table(
        [[Paragraph(_shape("تقرير سري — للاستخدام التربوي وولي الأمر المخوّل فقط"),
                    ParagraphStyle("conf", fontName=font_bold, fontSize=10, leading=15,
                                   textColor=colors.white, alignment=TA_CENTER))]],
        colWidths=[170 * mm],
    )
    confidential.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY_2)),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story += [identity_table, confidential, Spacer(1, 8 * mm)]
    story.append(Paragraph(_shape("التقارير الشهرية المضمّنة في هذا الملف"), h1))
    rows = [[Paragraph(_shape("الشهر"), cell_bold),
             Paragraph(_shape("مستوى الخطورة"), cell_bold),
             Paragraph(_shape("نسبة الخطورة"), cell_bold),
             Paragraph(_shape("رقم التقرير"), cell_bold),
             Paragraph(_shape("تاريخ الإنشاء"), cell_bold)]]
    for s in sections:
        level = normalize_risk_level(s.get("risk_level", ""))
        rows.append([
            Paragraph(_shape(month_label_ar(s.get("month", ""))), cell),
            Paragraph(_shape(risk_label_ar(level)), cell),
            Paragraph(_shape(f"{s.get('risk_percent', '—')}%"), cell),
            Paragraph(_shape(report_number(student_id, str(s.get("month", "")))), cell),
            Paragraph(_shape(str(s.get("generated_at", ""))[:10]), cell),
        ])
    table = Table(rows, colWidths=[26 * mm, 30 * mm, 30 * mm, 52 * mm, 32 * mm])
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
    for section_index, s in enumerate(sections):
        story.append(PageBreak())
        level = normalize_risk_level(s.get("risk_level", ""))
        month_no = report_number(student_id, str(s.get("month", "")))
        band = Table(
            [[RLImage(io.BytesIO(photo_png), width=16 * mm, height=16 * mm),
              Paragraph(_shape(
                  f"تقرير شهر {month_label_ar(s.get('month', ''))} — "
                  f"{student_name + ' (' + student_id + ')' if student_name else 'الطالب ' + student_id}"
                  f"{' | الفصل ' + class_name if class_name else ''} | {month_no}"),
                        ParagraphStyle("band", fontName=font_bold, fontSize=14, leading=20,
                                       textColor=colors.white, alignment=TA_RIGHT))]],
            colWidths=[20 * mm, 150 * mm],
        )
        band.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(NAVY_2)),
            ("LINEBELOW", (0, 0), (-1, -1), 2.5, colors.HexColor(RISK_COLORS.get(level, TEAL))),
            ("TOPPADDING", (0, 0), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story += [band, Spacer(1, 6 * mm)]
        meta = s.get("meta") or {}
        subjects = normalize_subjects(meta.get("subjects"))
        summary = subjects_summary(subjects)
        subject_label = (
            "، ".join(subject_label_ar(x["subject"]) for x in subjects) if subjects
            else subject_label_ar(meta.get("subject"))
        )
        meta_rows = [
            [Paragraph(_shape("المواد" if len(subjects) > 1 else "المادة"), cell_bold),
             Paragraph(_shape(subject_label), cell),
             Paragraph(_shape("مستوى الخطورة"), cell_bold),
             Paragraph(_shape(f"{risk_label_ar(level)} ({s.get('risk_percent', '—')}%)"), cell)],
            [Paragraph(_shape("درجة الفترة الأولى"), cell_bold),
             Paragraph(_shape(str(meta.get("G1", "—"))), cell),
             Paragraph(_shape("الغياب"), cell_bold),
             Paragraph(_shape(str(meta.get("absences", "—"))), cell)],
            [Paragraph(_shape("مرات الرسوب"), cell_bold),
             Paragraph(_shape(str(meta.get("failures", "—"))), cell),
             Paragraph(_shape("تاريخ الإنشاء"), cell_bold),
             Paragraph(_shape(str(s.get("generated_at", ""))[:10]), cell)],
            [Paragraph(_shape("درجة الفترة الثانية"), cell_bold),
             Paragraph(_shape(str(meta.get("G2", "—"))), cell),
             Paragraph(_shape("رقم التقرير"), cell_bold),
             Paragraph(_shape(month_no), cell)],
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

        # Executive summary 2x2 pastel tiles (proposal widget)
        def _num(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        _ = _num  # legacy helper kept for the G1/G2 fallback below
        avg_raw = _section_avg_pct(s)
        avg_pct = round(avg_raw) if avg_raw is not None else None
        prev = sections[section_index - 1] if section_index > 0 else None
        # Previous-month comparison: same subjects' prev_grade_percent when
        # supplied, else the previous section's average.
        prev_raw = summary.get("prev_average_percent")
        if prev_raw is None:
            prev_raw = _section_avg_pct(prev)
        prev_avg = round(prev_raw) if prev_raw is not None else None
        if avg_raw is not None and prev_raw is not None:
            diff = round(avg_raw - prev_raw, 1)
            improvement = (f"{diff:+.0f}%" if float(diff).is_integer()
                           else f"{diff:+.1f}%")
        else:
            improvement = "—"
        goals = {"Low": "4/5", "Medium": "2/5", "High": "1/5"}.get(level, "—")
        tile_value = ParagraphStyle("tileV", fontName=font_bold, fontSize=18, leading=24,
                                    textColor=colors.HexColor(NAVY), alignment=TA_RIGHT)
        tile_label = ParagraphStyle("tileL", fontName=font, fontSize=10, leading=14,
                                    textColor=colors.HexColor("#64748b"), alignment=TA_RIGHT)

        def _tile(value: str, label: str) -> list[Any]:
            return [Paragraph(_shape(value), tile_value),
                    Paragraph(_shape(label), tile_label)]

        tiles = Table(
            [[_tile(_fmt_pct(avg_raw), "المعدل العام"),
              _tile(improvement, "التحسّن الشهري")],
             [_tile(f"{s.get('risk_percent', '—')}%", f"مؤشر الخطورة ({risk_label_ar(level)})"),
              _tile(goals, "أهداف خطة التحسين (تقديري)")]],
            colWidths=[85 * mm, 85 * mm],
        )
        tiles.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#e3edfa")),
            ("BACKGROUND", (1, 0), (1, 0), colors.HexColor("#e0f4f3")),
            ("BACKGROUND", (0, 1), (0, 1), colors.HexColor("#fdf0d7")),
            ("BACKGROUND", (1, 1), (1, 1), colors.HexColor("#ece8fb")),
            ("ROUNDEDCORNERS", [6, 6, 6, 6]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ]))
        story += [Spacer(1, 5 * mm),
                  Paragraph(_shape("الملخص التنفيذي"), h2), tiles]

        # Progress chart across months up to this section + mint insight
        chart_png = _progress_chart_png(sections[: section_index + 1])
        if chart_png:
            story += [Paragraph(_shape("التقدم عبر الأشهر"), h2),
                      RLImage(io.BytesIO(chart_png), width=170 * mm, height=59.5 * mm)]
            if avg_pct is not None and prev_avg is not None:
                insight = (
                    f"تقدّم الطالب من {prev_avg}% إلى {avg_pct}%، وما زالت المادة الأضعف "
                    "تحتاج متابعة ودعمًا موجّهًا."
                    if avg_pct >= prev_avg else
                    f"تراجع المعدل من {prev_avg}% إلى {avg_pct}% — يُنصح بتكثيف خطة التدخل "
                    "ومراجعة أسباب التراجع مع المرشد."
                )
                insight_table = Table(
                    [[Paragraph(_shape(insight), body)]], colWidths=[170 * mm])
                insight_table.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#e0f4f3")),
                    ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#9adcd8")),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ]))
                story.append(insight_table)

        # Subject table with previous-month comparison. Multi-subject when
        # meta.subjects is present; otherwise the legacy single-subject row.
        def _delta_text(delta: float | None) -> str:
            if delta is None:
                return "—"
            sign = "+" if delta > 0 else ""
            return f"{sign}{delta:.0f}%" if float(delta).is_integer() else f"{sign}{delta:.1f}%"

        if subjects:
            subject_rows = [[
                Paragraph(_shape("المادة"), cell_bold),
                Paragraph(_shape("الشهر الحالي"), cell_bold),
                Paragraph(_shape("الشهر السابق"), cell_bold),
                Paragraph(_shape("التغيّر"), cell_bold),
                Paragraph(_shape("ملاحظات المعلم"), cell_bold),
            ]]
            for x in subjects:
                subject_rows.append([
                    Paragraph(_shape(subject_label_ar(x["subject"])), cell),
                    Paragraph(_shape(_fmt_pct(x["grade_percent"])), cell),
                    Paragraph(_shape(_fmt_pct(x["prev_grade_percent"])), cell),
                    Paragraph(_shape(_delta_text(x["delta_percent"])), cell),
                    Paragraph(_shape(x["teacher_notes"] or "—"), cell),
                ])
            subject_table = Table(
                subject_rows, colWidths=[32 * mm, 24 * mm, 24 * mm, 20 * mm, 70 * mm],
                repeatRows=1,
            )
            heading = "الأداء في المواد" if len(subjects) > 1 else "الأداء في المادة"
            verdict = (
                f"أقوى مادة: {subject_label_ar(summary['strongest_subject'])} "
                f"({_fmt_pct(summary['strongest_percent'])}) · المادة الأكثر احتياجًا "
                f"للدعم: {subject_label_ar(summary['needs_support_subject'])} "
                f"({_fmt_pct(summary['needs_support_percent'])})"
            )
        else:
            subject = subject_label_ar(meta.get("subject"))
            subject_rows = [
                [Paragraph(_shape("المادة"), cell_bold),
                 Paragraph(_shape("الشهر الحالي"), cell_bold),
                 Paragraph(_shape("الشهر السابق"), cell_bold),
                 Paragraph(_shape("التغيّر"), cell_bold)],
                [Paragraph(_shape(subject), cell),
                 Paragraph(_shape(f"{avg_pct}%" if avg_pct is not None else "—"), cell),
                 Paragraph(_shape(f"{prev_avg}%" if prev_avg is not None else "—"), cell),
                 Paragraph(_shape(improvement), cell)],
            ]
            subject_table = Table(subject_rows, colWidths=[42.5 * mm] * 4)
            heading = "الأداء في المادة"
            strongest = subject if avg_pct is not None and avg_pct >= 70 else "يُحدَّد بعد قياس مواد إضافية"
            needs_support = subject if avg_pct is not None and avg_pct < 70 else "لا مادة حرجة حاليًا"
            verdict = (
                f"أقوى مادة: {strongest} · المادة الأكثر احتياجًا للدعم: "
                f"{needs_support} · مهارات تحسّنت: المتابعة والانتظام · "
                "مهارات تحتاج تدريبًا: إدارة وقت المذاكرة"
            )
        subject_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(NAVY_2)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor(CANVAS)]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story += [Paragraph(_shape(heading), h2), subject_table,
                  Paragraph(_shape(verdict), body)]

        for heading, paragraphs in _parse_sections(str(s.get("text", ""))):
            story.append(Paragraph(_shape(heading), h2))
            for p in paragraphs:
                story.append(Paragraph(_shape(re.sub(r"\*\*(.+?)\*\*", r"\1", p)), body))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=20 * mm, leftMargin=20 * mm, topMargin=16 * mm, bottomMargin=20 * mm,
        title=f"سند — تقرير الطالب {student_id}", author="سند — نظام نجاح الطلاب والإنذار المبكر",
    )
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
