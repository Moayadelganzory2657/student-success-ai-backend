"""Arabic display labels + bilingual input normalization.

Machine identifiers (API fields, model feature names, stored enum keys such
as ``risk_level="High"``) stay English so API contracts do not break. This
module is the single place that maps those machine values to the Arabic
text end users see, and accepts Arabic (or legacy English) values back on
input, normalizing them to the machine form.
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------- months --

MONTHS_AR: list[str] = [
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]


def month_label_ar(month: Any) -> str:
    """``2026-12`` -> ``ديسمبر 2026`` (Western digits kept)."""
    match = re.search(r"(\d{4})-(0[1-9]|1[0-2])", str(month or ""))
    if not match:
        return str(month or "—")
    return f"{MONTHS_AR[int(match.group(2)) - 1]} {match.group(1)}"


def month_short_ar(month: Any) -> str:
    """``2026-12`` -> ``ديسمبر`` (chart axis labels)."""
    match = re.search(r"\d{4}-(0[1-9]|1[0-2])", str(month or ""))
    if not match:
        return str(month or "")
    return MONTHS_AR[int(match.group(1)) - 1]


# ------------------------------------------------------------- enum maps --

RISK_AR: dict[str, str] = {"Low": "منخفضة", "Medium": "متوسطة", "High": "عالية"}
_RISK_FROM_AR: dict[str, str] = {
    "منخفضة": "Low", "منخفض": "Low", "متوسطة": "Medium", "متوسط": "Medium",
    "عالية": "High", "عالي": "High", "مرتفعة": "High", "مرتفع": "High",
}

REVIEW_STATUS_AR: dict[str, str] = {
    "Pending Review": "بانتظار المراجعة",
    "Approved": "معتمدة",
    "Modified": "معدّلة",
    "In Progress": "قيد التنفيذ",
}

PLAN_STATUS_AR: dict[str, str] = {
    "Not Started": "لم تبدأ",
    "In Progress": "قيد التنفيذ",
    "Needs Review": "تحتاج مراجعة",
    "Completed": "مكتملة",
    "Stalled": "متعثرة",
}

HORIZON_AR: dict[str, str] = {"early": "مبكر", "late": "متأخر"}
_HORIZON_FROM_AR: dict[str, str] = {
    "مبكر": "early", "التنبؤ المبكر": "early",
    "متأخر": "late", "التنبؤ المتأخر": "late",
}

SUBJECT_AR: dict[str, str] = {"Math": "الرياضيات", "Portuguese": "اللغة البرتغالية"}
_SUBJECT_FROM_AR: dict[str, str] = {
    "الرياضيات": "Math", "رياضيات": "Math",
    "البرتغالية": "Portuguese", "اللغة البرتغالية": "Portuguese",
}

SYNC_STATUS_AR: dict[str, str] = {
    "synced": "تمت المزامنة", "pending_sync": "بانتظار المزامنة", "new": "جديد",
}

ROLE_AR: dict[str, str] = {
    "admin": "إدارة", "counselor": "مرشد", "teacher": "معلم", "parent": "ولي أمر",
}
ACCESS_AR: dict[str, str] = {"student": "طالب", "class": "فصل", "all": "الكل"}

# Student categorical feature values: machine -> Arabic display.
CATEGORY_VALUE_AR: dict[str, dict[str, str]] = {
    "sex": {"F": "أنثى", "M": "ذكر"},
    "address": {"U": "حضري", "R": "ريفي"},
    "famsize": {"GT3": "أكثر من 3", "LE3": "3 أو أقل"},
    "Pstatus": {"T": "يعيشان معًا", "A": "منفصلان"},
    "Mjob": {"at_home": "في المنزل", "health": "الرعاية الصحية",
             "other": "أخرى", "services": "الخدمات", "teacher": "التعليم"},
    "Fjob": {"at_home": "في المنزل", "health": "الرعاية الصحية",
             "other": "أخرى", "services": "الخدمات", "teacher": "التعليم"},
    "reason": {"course": "المقررات", "home": "قرب المنزل",
               "other": "أخرى", "reputation": "سمعة المدرسة"},
    "guardian": {"mother": "الأم", "father": "الأب", "other": "أخرى"},
    "subject": dict(SUBJECT_AR),
}
_YES_NO_AR = {"yes": "نعم", "no": "لا"}
for _field in ("schoolsup", "famsup", "paid", "activities", "nursery",
               "higher", "internet", "romantic"):
    CATEGORY_VALUE_AR[_field] = dict(_YES_NO_AR)


def _reverse(mapping: dict[str, str]) -> dict[str, str]:
    return {v: k for k, v in mapping.items()}


def _normalize(value: Any, ar_map: dict[str, str],
               extra_from_ar: dict[str, str] | None = None) -> str:
    text = str(value or "").strip()
    if text in ar_map:
        return text
    lowered = {k.lower(): k for k in ar_map}
    if text.lower() in lowered:
        return lowered[text.lower()]
    from_ar = _reverse(ar_map)
    if extra_from_ar:
        from_ar.update(extra_from_ar)
    return from_ar.get(text, text)


def normalize_risk_level(value: Any) -> str:
    """Arabic or English risk -> machine ``Low|Medium|High`` (passthrough)."""
    return _normalize(value, RISK_AR, _RISK_FROM_AR)


def risk_label_ar(value: Any) -> str:
    return RISK_AR.get(normalize_risk_level(value), str(value or "—"))


def normalize_review_status(value: Any) -> str:
    return _normalize(value, REVIEW_STATUS_AR)


def review_status_label_ar(value: Any) -> str:
    return REVIEW_STATUS_AR.get(normalize_review_status(value), str(value or "—"))


def normalize_plan_status(value: Any) -> str:
    """Plan status is stored/displayed in Arabic; accept English too."""
    text = str(value or "").strip()
    if text in PLAN_STATUS_AR.values():
        return text
    return PLAN_STATUS_AR.get(text, text)


def normalize_horizon(value: Any, default: str = "early") -> str:
    text = str(value or "").strip()
    if text in HORIZON_AR:
        return text
    if text.lower() in HORIZON_AR:
        return text.lower()
    return _HORIZON_FROM_AR.get(text, default)


def horizon_label_ar(value: Any) -> str:
    return HORIZON_AR.get(normalize_horizon(value), str(value or "—"))


def normalize_subject(value: Any) -> str:
    return _normalize(value, SUBJECT_AR, _SUBJECT_FROM_AR)


def subject_label_ar(value: Any) -> str:
    text = str(value or "").strip()
    return SUBJECT_AR.get(normalize_subject(text), text or "—")


def category_value_label_ar(field: str, value: Any) -> str:
    text = str(value if value is not None else "").strip()
    return CATEGORY_VALUE_AR.get(field, {}).get(text, text)


def normalize_category_value(field: str, value: Any) -> str | None:
    """Arabic display value -> machine value for a student feature.

    Returns None when the value is not a known Arabic label for the field
    (caller then falls back to the legacy English handling)."""
    text = str(value if value is not None else "").strip()
    for machine, label in CATEGORY_VALUE_AR.get(field, {}).items():
        if text == label:
            return machine
    if field == "subject":
        return _SUBJECT_FROM_AR.get(text)
    return None


# --------------------------------------------------------- header aliases --

# Arabic sheet/display header -> machine field. Mirrors HEADER_LABELS in
# integration/Code.gs plus the student feature labels (FEATURE_LABELS_AR).
HEADER_ALIASES_AR: dict[str, str] = {
    "معرّف_الطالب": "student_id",
    "المعرّف المجهول للطالب": "student_id",
    "رمز المدرسة": "school",
    "الجنس": "sex",
    "عمر الطالب": "age",
    "نوع السكن (حضري/ريفي)": "address",
    "حجم الأسرة": "famsize",
    "حالة إقامة الوالدين": "Pstatus",
    "المستوى التعليمي للأم": "Medu",
    "المستوى التعليمي للأب": "Fedu",
    "مهنة الأم": "Mjob",
    "مهنة الأب": "Fjob",
    "سبب اختيار المدرسة": "reason",
    "ولي الأمر المسؤول": "guardian",
    "مدة التنقل إلى المدرسة": "traveltime",
    "ساعات المذاكرة الأسبوعية": "studytime",
    "مرات الرسوب السابق": "failures",
    "الدعم الأكاديمي المدرسي": "schoolsup",
    "الدعم التعليمي الأسري": "famsup",
    "الدروس الإضافية المدفوعة": "paid",
    "الأنشطة اللاصفية": "activities",
    "الالتحاق برياض الأطفال": "nursery",
    "الطموح للتعليم العالي": "higher",
    "توفر الإنترنت المنزلي": "internet",
    "الارتباط العاطفي": "romantic",
    "جودة العلاقات الأسرية": "famrel",
    "وقت الفراغ بعد المدرسة": "freetime",
    "الخروج الاجتماعي مع الأقران": "goout",
    "عادات سلبية أيام الأسبوع": "Dalc",
    "عادات سلبية نهاية الأسبوع": "Walc",
    "الحالة الصحية العامة": "health",
    "عدد أيام الغياب": "absences",
    "درجة الفترة الأولى": "G1",
    "درجة الفترة الثانية": "G2",
    "المادة الدراسية": "subject",
    "المادة": "subject",
    "حالة_المزامنة": "sync_status",
    "آخر_تحديث": "updated_at",
    "احتمال_الخطورة": "risk_probability",
    "نسبة_الخطورة": "risk_percent",
    "مستوى_الخطورة": "risk_level",
    "أبرز_عوامل_الخطورة": "top_risk_drivers",
    "إجراء_خلال_48_ساعة": "immediate_action_48h",
    "معرّفات_المصادر": "grounded_source_ids",
    "وقت_المزامنة": "synced_at",
    "حالة_المراجعة": "review_status",
    "ملاحظات_المختص": "specialist_notes",
    "رابط_تقرير_PDF": "pdf_report_url",
    "نوع_التنبؤ": "horizon",
    "الأولوية": "priority",
    "الملخص_التنفيذي": "executive_summary",
    "إجراءات_خلال_48_ساعة": "immediate_actions_48h",
    "المراحل_الأسبوعية": "weekly_milestones",
    "مؤشرات_الأداء": "kpis",
    "حالة_الخطة": "plan_status",
    "الشهر": "month",
    "النسبة_المئوية_للدرجة": "grade_percent",
    "ملاحظات_المعلم": "teacher_notes",
    "التاريخ": "date",
    "بريد_المنفّذ": "by_email",
    "الإجراء": "action",
    "النتيجة": "result",
}

# Sheet tab names: Arabic (current) <-> legacy English.
SHEET_NAME_AR: dict[str, str] = {
    "Students": "الطلاب",
    "AI_Intervention_Sync": "نتائج_الذكاء_الاصطناعي",
}
SHEET_NAME_LEGACY: dict[str, str] = _reverse(SHEET_NAME_AR)


def sheet_name_candidates(name: str) -> list[str]:
    """Arabic name first, then the legacy English name (and vice versa)."""
    text = str(name or "").strip()
    candidates = [text]
    if text in SHEET_NAME_AR:
        candidates.insert(0, SHEET_NAME_AR[text])
    elif text in SHEET_NAME_LEGACY:
        candidates.append(SHEET_NAME_LEGACY[text])
    return candidates


def canonicalize_record_keys(record: dict[str, Any]) -> dict[str, Any]:
    """Map Arabic display headers in a record to machine field names.

    Machine keys already present win; unknown keys pass through unchanged
    (identity columns such as الاسم/الفصل stay as they are)."""
    out: dict[str, Any] = {}
    for key, value in record.items():
        machine = HEADER_ALIASES_AR.get(str(key).strip(), key)
        if machine not in out:
            out[machine] = value
    return out
