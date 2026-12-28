"""Shared ML scoring, validation, local explainability, presets, and Excel export engine."""

from __future__ import annotations

import csv
import io
import json
import uuid
from functools import lru_cache
from typing import Any, Literal

import joblib
import numpy as np
import pandas as pd

from backend.core.arabic import (
    canonicalize_record_keys,
    category_value_label_ar,
    normalize_category_value,
    normalize_horizon,
    risk_label_ar,
    subject_label_ar,
)
from backend.core.config import (
    DATA_PATH,
    EARLY_MODEL_PATH,
    EARLY_TEMPLATE_CSV,
    EARLY_TEMPLATE_XLSX,
    LATE_MODEL_PATH,
    LATE_TEMPLATE_CSV,
    LATE_TEMPLATE_XLSX,
    METRICS_PATH,
    PII_KEYWORDS,
    RISK_HIGH_CUTOFF,
    RISK_LOW_CUTOFF,
)

HorizonType = Literal["early", "late"]

FEATURE_LABELS_EN: dict[str, str] = {
    "G1": "G1 – Period 1 Grade",
    "G2": "G2 – Period 2 Grade",
    "absences": "Absences (Days)",
    "failures": "Prior Failures",
    "subject": "Subject",
    "studytime": "Weekly Study Time",
    "schoolsup": "School Support",
    "famsup": "Family Support",
    "paid": "Extra Paid Tutoring",
    "higher": "Higher Education Aspiration",
    "goout": "Social Going Out",
    "freetime": "Free Time",
    "Dalc": "Weekday Alcohol",
    "Walc": "Weekend Alcohol",
    "health": "Health Status",
    "Medu": "Mother Education",
    "Fedu": "Father Education",
    "Mjob": "Mother Occupation",
    "Fjob": "Father Occupation",
    "guardian": "Guardian",
    "reason": "School Choice Reason",
    "traveltime": "Home-to-School Travel Time",
    "activities": "Extracurricular Activities",
    "nursery": "Nursery Attendance",
    "internet": "Home Internet Access",
    "romantic": "Romantic Relationship",
    "famrel": "Family Relationship Quality",
    "famsize": "Family Size",
    "Pstatus": "Parent Cohabitation Status",
    "address": "Residence Type",
    "school": "School Code",
    "sex": "Gender",
    "age": "Student Age",
}

FEATURE_LABELS_AR: dict[str, str] = {
    "G1": "درجة الفترة الأولى",
    "G2": "درجة الفترة الثانية",
    "absences": "عدد أيام الغياب",
    "failures": "مرات الرسوب السابق",
    "subject": "المادة الدراسية",
    "studytime": "ساعات المذاكرة الأسبوعية",
    "schoolsup": "الدعم الأكاديمي المدرسي",
    "famsup": "الدعم التعليمي الأسري",
    "paid": "الدروس الإضافية المدفوعة",
    "higher": "الطموح للتعليم العالي",
    "goout": "الخروج الاجتماعي مع الأقران",
    "freetime": "وقت الفراغ بعد المدرسة",
    "Dalc": "عادات سلبية أيام الأسبوع",
    "Walc": "عادات سلبية نهاية الأسبوع",
    "health": "الحالة الصحية العامة",
    "Medu": "المستوى التعليمي للأم",
    "Fedu": "المستوى التعليمي للأب",
    "Mjob": "مهنة الأم",
    "Fjob": "مهنة الأب",
    "guardian": "ولي الأمر المسؤول",
    "reason": "سبب اختيار المدرسة",
    "traveltime": "مدة التنقل إلى المدرسة",
    "activities": "الأنشطة اللاصفية",
    "nursery": "الالتحاق برياض الأطفال",
    "internet": "توفر الإنترنت المنزلي",
    "romantic": "الارتباط العاطفي",
    "famrel": "جودة العلاقات الأسرية",
    "famsize": "حجم الأسرة",
    "Pstatus": "حالة إقامة الوالدين",
    "address": "نوع السكن (حضري/ريفي)",
    "school": "رمز المدرسة",
    "sex": "الجنس",
    "age": "عمر الطالب",
}

FEATURE_LABELS: dict[str, str] = {
    k: f"{FEATURE_LABELS_EN[k]} | {FEATURE_LABELS_AR[k]}" for k in FEATURE_LABELS_EN
}

RISK_COLORS: dict[str, str] = {
    "Low": "#16a34a",
    "Medium": "#d97706",
    "High": "#dc2626",
}

FEATURE_DEFAULTS: dict[str, Any] = {
    "school": "GP",
    "sex": "F",
    "age": 17,
    "address": "U",
    "famsize": "GT3",
    "Pstatus": "T",
    "Medu": 2,
    "Fedu": 2,
    "Mjob": "other",
    "Fjob": "other",
    "reason": "course",
    "guardian": "mother",
    "traveltime": 1,
    "studytime": 2,
    "failures": 0,
    "schoolsup": "no",
    "famsup": "yes",
    "paid": "no",
    "activities": "yes",
    "nursery": "yes",
    "higher": "yes",
    "internet": "yes",
    "romantic": "no",
    "famrel": 4,
    "freetime": 3,
    "goout": 3,
    "Dalc": 1,
    "Walc": 1,
    "health": 3,
    "absences": 4,
    "G1": 11,
    "G2": 11,
    "subject": "Math",
}

FEATURE_METADATA: dict[str, dict[str, Any]] = {
    "G1": {
        "feature": "G1",
        "label_en": FEATURE_LABELS_EN["G1"],
        "label_ar": FEATURE_LABELS_AR["G1"],
        "kind": "numeric",
        "category": "academic",
        "min": 0,
        "max": 20,
        "default": 11,
        "essential": True,
        "help_ar": "درجة الاختبار الفترية الأولى من 0 إلى 20.",
    },
    "G2": {
        "feature": "G2",
        "label_en": FEATURE_LABELS_EN["G2"],
        "label_ar": FEATURE_LABELS_AR["G2"],
        "kind": "numeric",
        "category": "academic",
        "min": 0,
        "max": 20,
        "default": 11,
        "essential": True,
        "help_ar": "درجة الفترة الثانية من 0 إلى 20 (تُستخدم في التنبؤ المتأخر فقط وتُستبعد من المبكر).",
    },
    "subject": {
        "feature": "subject",
        "label_en": FEATURE_LABELS_EN["subject"],
        "label_ar": FEATURE_LABELS_AR["subject"],
        "kind": "categorical",
        "category": "academic",
        "allowed_values": ["Math", "Portuguese"],
        "default": "Math",
        "essential": True,
        "help_ar": "المادة الدراسية المسجلة في النموذج المرجعي.",
    },
    "absences": {
        "feature": "absences",
        "label_en": FEATURE_LABELS_EN["absences"],
        "label_ar": FEATURE_LABELS_AR["absences"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 0,
        "max": 365,
        "default": 4,
        "essential": True,
        "help_ar": "إجمالي أيام الغياب المسجلة (0 فأكثر).",
    },
    "failures": {
        "feature": "failures",
        "label_en": FEATURE_LABELS_EN["failures"],
        "label_ar": FEATURE_LABELS_AR["failures"],
        "kind": "numeric",
        "category": "academic",
        "min": 0,
        "max": 10,
        "default": 0,
        "essential": True,
        "help_ar": "عدد مرات الرسوب أو التعثر السابقة.",
    },
    "studytime": {
        "feature": "studytime",
        "label_en": FEATURE_LABELS_EN["studytime"],
        "label_ar": FEATURE_LABELS_AR["studytime"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 4,
        "default": 2,
        "essential": True,
        "help_ar": "1: أقل من ساعتين | 2: 2-5 ساعات | 3: 5-10 ساعات | 4: أكثر من 10 ساعات أسبوعياً.",
    },
    "schoolsup": {
        "feature": "schoolsup",
        "label_en": FEATURE_LABELS_EN["schoolsup"],
        "label_ar": FEATURE_LABELS_AR["schoolsup"],
        "kind": "categorical",
        "category": "academic",
        "allowed_values": ["no", "yes"],
        "default": "no",
        "essential": True,
        "help_ar": "هل يتلقى الطالب دعماً أكاديمياً إضافياً من المدرسة؟",
    },
    "famsup": {
        "feature": "famsup",
        "label_en": FEATURE_LABELS_EN["famsup"],
        "label_ar": FEATURE_LABELS_AR["famsup"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["no", "yes"],
        "default": "yes",
        "essential": True,
        "help_ar": "هل يتوفر دعم تعليمي ومتابعة من الأسرة؟",
    },
    "famrel": {
        "feature": "famrel",
        "label_en": FEATURE_LABELS_EN["famrel"],
        "label_ar": FEATURE_LABELS_AR["famrel"],
        "kind": "numeric",
        "category": "family_social",
        "min": 1,
        "max": 5,
        "default": 4,
        "essential": True,
        "help_ar": "جودة العلاقات الأسرية من 1 (ضعيفة جداً) إلى 5 (ممتازة).",
    },
    "goout": {
        "feature": "goout",
        "label_en": FEATURE_LABELS_EN["goout"],
        "label_ar": FEATURE_LABELS_AR["goout"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 5,
        "default": 3,
        "essential": True,
        "help_ar": "معدل الخروج مع الأصدقاء من 1 (منخفض جداً) إلى 5 (مرتفع جداً).",
    },
    "higher": {
        "feature": "higher",
        "label_en": FEATURE_LABELS_EN["higher"],
        "label_ar": FEATURE_LABELS_AR["higher"],
        "kind": "categorical",
        "category": "academic",
        "allowed_values": ["no", "yes"],
        "default": "yes",
        "essential": True,
        "help_ar": "هل يرغب الطالب في إكمال التعليم الجامعي؟",
    },
    "health": {
        "feature": "health",
        "label_en": FEATURE_LABELS_EN["health"],
        "label_ar": FEATURE_LABELS_AR["health"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 5,
        "default": 3,
        "essential": False,
        "help_ar": "الحالة الصحية من 1 (ضعيفة) إلى 5 (ممتازة).",
    },
    "age": {
        "feature": "age",
        "label_en": FEATURE_LABELS_EN["age"],
        "label_ar": FEATURE_LABELS_AR["age"],
        "kind": "numeric",
        "category": "demographics",
        "min": 5,
        "max": 30,
        "default": 17,
        "essential": False,
    },
    "sex": {
        "feature": "sex",
        "label_en": FEATURE_LABELS_EN["sex"],
        "label_ar": FEATURE_LABELS_AR["sex"],
        "kind": "categorical",
        "category": "demographics",
        "allowed_values": ["F", "M"],
        "default": "F",
        "essential": False,
    },
    "school": {
        "feature": "school",
        "label_en": FEATURE_LABELS_EN["school"],
        "label_ar": FEATURE_LABELS_AR["school"],
        "kind": "categorical",
        "category": "demographics",
        "allowed_values": ["GP", "MS"],
        "default": "GP",
        "essential": False,
    },
    "address": {
        "feature": "address",
        "label_en": FEATURE_LABELS_EN["address"],
        "label_ar": FEATURE_LABELS_AR["address"],
        "kind": "categorical",
        "category": "demographics",
        "allowed_values": ["U", "R"],
        "default": "U",
        "essential": False,
    },
    "famsize": {
        "feature": "famsize",
        "label_en": FEATURE_LABELS_EN["famsize"],
        "label_ar": FEATURE_LABELS_AR["famsize"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["GT3", "LE3"],
        "default": "GT3",
        "essential": False,
    },
    "Pstatus": {
        "feature": "Pstatus",
        "label_en": FEATURE_LABELS_EN["Pstatus"],
        "label_ar": FEATURE_LABELS_AR["Pstatus"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["T", "A"],
        "default": "T",
        "essential": False,
    },
    "Medu": {
        "feature": "Medu",
        "label_en": FEATURE_LABELS_EN["Medu"],
        "label_ar": FEATURE_LABELS_AR["Medu"],
        "kind": "numeric",
        "category": "family_social",
        "min": 0,
        "max": 4,
        "default": 2,
        "essential": False,
    },
    "Fedu": {
        "feature": "Fedu",
        "label_en": FEATURE_LABELS_EN["Fedu"],
        "label_ar": FEATURE_LABELS_AR["Fedu"],
        "kind": "numeric",
        "category": "family_social",
        "min": 0,
        "max": 4,
        "default": 2,
        "essential": False,
    },
    "Mjob": {
        "feature": "Mjob",
        "label_en": FEATURE_LABELS_EN["Mjob"],
        "label_ar": FEATURE_LABELS_AR["Mjob"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["at_home", "health", "other", "services", "teacher"],
        "default": "other",
        "essential": False,
    },
    "Fjob": {
        "feature": "Fjob",
        "label_en": FEATURE_LABELS_EN["Fjob"],
        "label_ar": FEATURE_LABELS_AR["Fjob"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["at_home", "health", "other", "services", "teacher"],
        "default": "other",
        "essential": False,
    },
    "reason": {
        "feature": "reason",
        "label_en": FEATURE_LABELS_EN["reason"],
        "label_ar": FEATURE_LABELS_AR["reason"],
        "kind": "categorical",
        "category": "demographics",
        "allowed_values": ["course", "home", "other", "reputation"],
        "default": "course",
        "essential": False,
    },
    "guardian": {
        "feature": "guardian",
        "label_en": FEATURE_LABELS_EN["guardian"],
        "label_ar": FEATURE_LABELS_AR["guardian"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["mother", "father", "other"],
        "default": "mother",
        "essential": False,
    },
    "traveltime": {
        "feature": "traveltime",
        "label_en": FEATURE_LABELS_EN["traveltime"],
        "label_ar": FEATURE_LABELS_AR["traveltime"],
        "kind": "numeric",
        "category": "demographics",
        "min": 1,
        "max": 4,
        "default": 1,
        "essential": False,
    },
    "paid": {
        "feature": "paid",
        "label_en": FEATURE_LABELS_EN["paid"],
        "label_ar": FEATURE_LABELS_AR["paid"],
        "kind": "categorical",
        "category": "academic",
        "allowed_values": ["no", "yes"],
        "default": "no",
        "essential": False,
    },
    "activities": {
        "feature": "activities",
        "label_en": FEATURE_LABELS_EN["activities"],
        "label_ar": FEATURE_LABELS_AR["activities"],
        "kind": "categorical",
        "category": "attendance_behavior",
        "allowed_values": ["no", "yes"],
        "default": "yes",
        "essential": False,
    },
    "nursery": {
        "feature": "nursery",
        "label_en": FEATURE_LABELS_EN["nursery"],
        "label_ar": FEATURE_LABELS_AR["nursery"],
        "kind": "categorical",
        "category": "demographics",
        "allowed_values": ["no", "yes"],
        "default": "yes",
        "essential": False,
    },
    "internet": {
        "feature": "internet",
        "label_en": FEATURE_LABELS_EN["internet"],
        "label_ar": FEATURE_LABELS_AR["internet"],
        "kind": "categorical",
        "category": "family_social",
        "allowed_values": ["no", "yes"],
        "default": "yes",
        "essential": False,
    },
    "romantic": {
        "feature": "romantic",
        "label_en": FEATURE_LABELS_EN["romantic"],
        "label_ar": FEATURE_LABELS_AR["romantic"],
        "kind": "categorical",
        "category": "attendance_behavior",
        "allowed_values": ["no", "yes"],
        "default": "no",
        "essential": False,
    },
    "freetime": {
        "feature": "freetime",
        "label_en": FEATURE_LABELS_EN["freetime"],
        "label_ar": FEATURE_LABELS_AR["freetime"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 5,
        "default": 3,
        "essential": False,
    },
    "Dalc": {
        "feature": "Dalc",
        "label_en": FEATURE_LABELS_EN["Dalc"],
        "label_ar": FEATURE_LABELS_AR["Dalc"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 5,
        "default": 1,
        "essential": False,
    },
    "Walc": {
        "feature": "Walc",
        "label_en": FEATURE_LABELS_EN["Walc"],
        "label_ar": FEATURE_LABELS_AR["Walc"],
        "kind": "numeric",
        "category": "attendance_behavior",
        "min": 1,
        "max": 5,
        "default": 1,
        "essential": False,
    },
}

STUDENT_PRESETS: dict[str, dict[str, Any]] = {
    "high_risk": {
        "preset_id": "high_risk",
        "label_ar": "طالب خطورة مرتفعة (تدخل عاجل)",
        "label_en": "High-Risk Profile (Urgent Support)",
        "description_ar": "طالب بعلامات متدنية في الفترة الأولى والثانية مع غياب مرتفع وتعثر سابق وضعف وقت المذاكرة.",
        "description_en": "Student with low period grades, high absences, prior failures, and low weekly study time.",
        "payload": {
            **FEATURE_DEFAULTS,
            "student_id": "PRESET-HIGH-01",
            "subject": "Math",
            "G1": 6,
            "G2": 6,
            "absences": 14,
            "failures": 2,
            "studytime": 1,
            "schoolsup": "no",
            "famsup": "no",
            "famrel": 2,
            "goout": 5,
            "higher": "no",
            "guardian": "other",
            "health": 2,
        },
    },
    "medium_risk": {
        "preset_id": "medium_risk",
        "label_ar": "طالب خطورة متوسطة (متابعة موجهة)",
        "label_en": "Medium-Risk Profile (Targeted Monitoring)",
        "description_ar": "طالب بأداء حدودي (9-10/20) وغياب متوسط يحتاج إلى تقوية وتنظيم المذاكرة.",
        "description_en": "Borderline performance (9-10/20) with moderate absences needing targeted tutoring and coaching.",
        "payload": {
            **FEATURE_DEFAULTS,
            "student_id": "PRESET-MED-01",
            "subject": "Math",
            "G1": 10,
            "G2": 10,
            "absences": 6,
            "failures": 0,
            "studytime": 2,
            "schoolsup": "no",
            "famsup": "yes",
            "famrel": 4,
            "goout": 3,
            "higher": "yes",
            "health": 3,
        },
    },
    "low_risk": {
        "preset_id": "low_risk",
        "label_ar": "طالب مستقر الأداء (خطورة منخفضة)",
        "label_en": "Low-Risk Profile (On Track)",
        "description_ar": "طالب بتحصيل مرتفع والتزام بالحضور وعادات مذاكرة منتظمة ودعم أسري قوي.",
        "description_en": "Strong academic achievement, consistent attendance, structured study habits, and family support.",
        "payload": {
            **FEATURE_DEFAULTS,
            "student_id": "PRESET-LOW-01",
            "subject": "Portuguese",
            "G1": 15,
            "G2": 16,
            "absences": 1,
            "failures": 0,
            "studytime": 3,
            "schoolsup": "no",
            "famsup": "yes",
            "famrel": 5,
            "goout": 2,
            "higher": "yes",
            "health": 5,
        },
    },
}


# ---------------------------------------------------------------------------
# Cached Data & Artifact Loaders
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def load_default_data() -> pd.DataFrame:
    return pd.read_csv(DATA_PATH)


@lru_cache(maxsize=1)
def load_models_and_metrics() -> tuple[Any, Any, dict[str, Any]]:
    early_model = joblib.load(EARLY_MODEL_PATH)
    late_model = joblib.load(LATE_MODEL_PATH)
    with open(METRICS_PATH, "r", encoding="utf-8") as f:
        metrics = json.load(f)
    return early_model, late_model, metrics


def get_model_and_info(horizon: HorizonType = "early") -> tuple[Any, dict[str, Any], dict[str, Any]]:
    horizon = normalize_horizon(horizon, default="")  # type: ignore[assignment]
    early_model, late_model, metrics = load_models_and_metrics()
    if horizon == "early":
        return early_model, metrics["early_prediction"], metrics
    if horizon == "late":
        return late_model, metrics["late_prediction"], metrics
    raise ValueError("نوع التنبؤ غير صالح؛ المطلوب مبكر أو متأخر.")


def get_template_bytes(horizon: HorizonType, fmt: Literal["csv", "xlsx"]) -> bytes:
    """Load canonical early/late upload templates or generate fallback bytes."""
    early_model, late_model, metrics = load_models_and_metrics()
    _ = (early_model, late_model)
    default_df = load_default_data()
    if horizon == "early":
        cols = metrics["early_prediction"]["features_used"]
        path = EARLY_TEMPLATE_CSV if fmt == "csv" else EARLY_TEMPLATE_XLSX
    else:
        cols = metrics["late_prediction"]["features_used"]
        path = LATE_TEMPLATE_CSV if fmt == "csv" else LATE_TEMPLATE_XLSX
    if path.exists():
        return path.read_bytes()
    return _fallback_template_bytes(cols, default_df, fmt)


# ---------------------------------------------------------------------------
# Risk Classification, Parsing, Validation & Normalization
# ---------------------------------------------------------------------------
def classify_risk(prob: float) -> Literal["Low", "Medium", "High"]:
    if prob >= RISK_HIGH_CUTOFF:
        return "High"
    if prob >= RISK_LOW_CUTOFF:
        return "Medium"
    return "Low"


def risk_badge(level: str) -> str:
    icon = {"High": "🔴", "Medium": "🟡", "Low": "🟢"}.get(level, "")
    return f"{icon} {risk_label_ar(level)}".strip()


def detect_csv_delimiter(text_sample: str) -> str:
    first_lines = [ln for ln in text_sample.splitlines() if ln.strip()][:5]
    sample_block = "\n".join(first_lines)
    if not sample_block:
        return ","
    try:
        dialect = csv.Sniffer().sniff(sample_block, delimiters=[",", ";", "\t"])
        if dialect.delimiter in (",", ";", "\t"):
            return dialect.delimiter
    except csv.Error:
        pass
    header = first_lines[0]
    if header.count(";") > header.count(","):
        return ";"
    return ","


def _canonicalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Rename Arabic display headers to machine fields (legacy English
    headers pass through unchanged)."""
    rename = {}
    for col in df.columns:
        machine = canonicalize_record_keys({str(col): None})
        target = next(iter(machine))
        if target != col and target not in df.columns:
            rename[col] = target
    return df.rename(columns=rename) if rename else df


def parse_uploaded_file(file_bytes: bytes, filename: str) -> tuple[pd.DataFrame, str]:
    if not file_bytes:
        raise ValueError("الملف المرفوع فارغ.")
    lower_name = (filename or "").lower()
    if lower_name.endswith(".xlsx") or lower_name.endswith(".xls"):
        try:
            df = pd.read_excel(io.BytesIO(file_bytes))
            return _canonicalize_columns(df), "excel"
        except Exception as exc:
            raise ValueError("تعذر قراءة ملف Excel المرفوع.") from exc

    if not (lower_name.endswith(".csv") or lower_name.endswith(".txt") or "." not in lower_name):
        raise ValueError("صيغة الملف غير مدعومة؛ المطلوب ملف CSV أو Excel.")

    decoded = None
    for enc in ("utf-8-sig", "utf-8", "cp1256", "latin-1"):
        try:
            decoded = file_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        raise ValueError("تعذر قراءة ترميز ملف CSV المرفوع.")

    delim = detect_csv_delimiter(decoded)
    try:
        df = pd.read_csv(io.StringIO(decoded), sep=delim)
    except Exception as exc:
        raise ValueError("تعذر قراءة ملف CSV المرفوع.") from exc
    if len(df.columns) == 1 and ";" in str(df.columns[0]):
        delim = ";"
        df = pd.read_csv(io.StringIO(decoded), sep=delim)
    return _canonicalize_columns(df), f"csv (sep='{delim}')"


def detect_pii_columns(columns: list[str]) -> list[str]:
    flagged = []
    for col in columns:
        col_norm = str(col).strip().lower()
        if col_norm == "student_id":
            continue
        if any(kw in col_norm for kw in PII_KEYWORDS):
            flagged.append(col)
    return flagged


def strip_pii_from_dict(record: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of record with all direct PII keys removed."""
    pii_keys = set(detect_pii_columns(list(record.keys())))
    return {k: v for k, v in record.items() if k not in pii_keys}


def validate_uploaded_df(
    df: pd.DataFrame, early_cols: list[str], late_cols: list[str]
) -> dict[str, Any]:
    cols = list(df.columns)
    pii_cols = detect_pii_columns(cols)
    missing_early = [c for c in early_cols if c not in cols]
    missing_late = [c for c in late_cols if c not in cols]

    union_present = [c for c in dict.fromkeys(early_cols + late_cols) if c in cols]
    null_series = df[union_present].isna().sum() if union_present else pd.Series(dtype=int)
    missing_by_col = (
        null_series[null_series > 0]
        .rename("missing_count")
        .reset_index()
        .rename(columns={"index": "column"})
    )
    if not missing_by_col.empty:
        missing_by_col["missing_pct"] = (missing_by_col["missing_count"] / max(len(df), 1) * 100).round(1)

    range_issues: list[str] = []
    for grade_col in ("G1", "G2"):
        if grade_col in cols:
            s_num = pd.to_numeric(df[grade_col], errors="coerce")
            non_numeric = int((df[grade_col].notna() & s_num.isna()).sum())
            out_of_range = int(((s_num < 0) | (s_num > 20)).sum())
            if non_numeric > 0:
                range_issues.append(
                    f"عمود {FEATURE_LABELS_AR.get(grade_col, grade_col)} يحتوي {non_numeric} قيمة غير رقمية (ستُعالج كقيمة مفقودة)."
                )
            if out_of_range > 0:
                range_issues.append(f"عمود {FEATURE_LABELS_AR.get(grade_col, grade_col)} يحتوي {out_of_range} قيمة خارج النطاق 0–20.")

    if "absences" in cols:
        s_abs = pd.to_numeric(df["absences"], errors="coerce")
        non_numeric_abs = int((df["absences"].notna() & s_abs.isna()).sum())
        neg_abs = int((s_abs < 0).sum())
        if non_numeric_abs > 0:
            range_issues.append(
                f"عمود عدد أيام الغياب يحتوي {non_numeric_abs} قيمة غير رقمية (ستُعالج كقيمة مفقودة)."
            )
        if neg_abs > 0:
            range_issues.append(f"عمود عدد أيام الغياب يحتوي {neg_abs} قيمة سالبة.")

    other_numeric_checks = (
        "age", "Medu", "Fedu", "traveltime", "studytime",
        "failures", "famrel", "freetime", "goout", "Dalc", "Walc", "health",
    )
    for ncol in other_numeric_checks:
        if ncol in cols:
            s_col = pd.to_numeric(df[ncol], errors="coerce")
            non_num_cnt = int((df[ncol].notna() & s_col.isna()).sum())
            if non_num_cnt > 0:
                range_issues.append(
                    f"عمود {FEATURE_LABELS_AR.get(ncol, ncol)} يحتوي {non_num_cnt} قيمة غير رقمية (ستُعالج كقيمة مفقودة)."
                )

    if "age" in cols:
        s_age = pd.to_numeric(df["age"], errors="coerce")
        odd_age = int(((s_age < 5) | (s_age > 30)).sum())
        if odd_age > 0:
            range_issues.append(f"عمود عمر الطالب يحتوي {odd_age} قيمة خارج النطاق المدرسي المعتاد (5–30).")

    return {
        "n_rows": len(df),
        "n_cols": len(cols),
        "pii_cols": pii_cols,
        "missing_early": missing_early,
        "missing_late": missing_late,
        "early_compatible": len(missing_early) == 0,
        "late_compatible": len(missing_late) == 0,
        "missing_by_col": missing_by_col,
        "total_missing_cells": int(null_series.sum()) if len(null_series) else 0,
        "range_issues": range_issues,
    }


def _canonicalize_category(col: str, raw_val: Any, allowed: list[str]) -> str:
    text = str(raw_val).strip()
    if text in allowed:
        return text
    lower_map = {opt.lower(): opt for opt in allowed}
    if text.lower() in lower_map:
        return lower_map[text.lower()]
    arabic = normalize_category_value(col, text)
    if arabic is not None and arabic in allowed:
        return arabic
    if col == "subject":
        if text.lower() in ("math", "mathematics"):
            return "Math"
        if text.lower() in ("portuguese", "por"):
            return "Portuguese"
    allowed_ar = "، ".join(category_value_label_ar(col, opt) for opt in allowed)
    raise ValueError(
        f"قيمة غير صالحة لحقل {FEATURE_LABELS_AR.get(col, col)}: '{raw_val}'. "
        f"القيم المسموحة: {allowed_ar}."
    )


def normalize_student_payload(
    payload: dict[str, Any],
    horizon: HorizonType = "early",
    default_prefix: str = "MAN",
) -> pd.DataFrame:
    """
    Validate and normalize a single student payload into a clean 1-row DataFrame:
      - Fills omitted optional features with FEATURE_DEFAULTS
      - Strips direct PII keys
      - Strictly excludes G2 & G3 in 'early' mode, and strictly excludes G3 in 'late' mode
      - Raises ValueError on out-of-range numeric bounds or invalid categories
    """
    if not isinstance(payload, dict):
        raise ValueError("بيانات الطالب يجب أن تكون كائن JSON.")
    horizon = normalize_horizon(horizon, default="")  # type: ignore[assignment]
    if horizon not in ("early", "late"):
        raise ValueError("نوع التنبؤ غير صالح؛ المطلوب مبكر أو متأخر.")
    payload = canonicalize_record_keys(payload)

    _, active_info, _ = get_model_and_info(horizon)
    feature_cols: list[str] = active_info["features_used"]

    clean_input = strip_pii_from_dict(payload)
    # Anti-leakage enforcement
    clean_input.pop("G3", None)
    if horizon == "early":
        clean_input.pop("G2", None)

    raw_sid = clean_input.get("student_id")
    if raw_sid is None or str(raw_sid).strip() == "":
        student_id = f"{default_prefix}-{uuid.uuid4().hex[:6].upper()}"
    else:
        student_id = str(raw_sid).strip()

    normalized: dict[str, Any] = {"student_id": student_id}
    for col in feature_cols:
        meta = FEATURE_METADATA[col]
        val = clean_input.get(col, FEATURE_DEFAULTS[col])
        if val is None or (isinstance(val, float) and np.isnan(val)) or (isinstance(val, str) and val.strip() == ""):
            val = FEATURE_DEFAULTS[col]

        if meta["kind"] == "numeric":
            if isinstance(val, bool):
                raise ValueError(f"حقل {FEATURE_LABELS_AR.get(col, col)} يجب أن يكون رقميًا.")
            try:
                num_val = float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"حقل {FEATURE_LABELS_AR.get(col, col)} يجب أن يكون رقميًا (القيمة: {val}).") from exc
            if np.isnan(num_val) or np.isinf(num_val):
                raise ValueError(f"حقل {FEATURE_LABELS_AR.get(col, col)} لا يقبل قيمة مفقودة أو لا نهائية.")
            min_v = meta["min"]
            max_v = meta["max"]
            if num_val < min_v or num_val > max_v:
                raise ValueError(
                    f"قيمة حقل {FEATURE_LABELS_AR.get(col, col)} ({num_val:g}) "
                    f"خارج النطاق المسموح [{min_v}، {max_v}]."
                )
            normalized[col] = int(num_val) if float(num_val).is_integer() else float(num_val)
        else:
            normalized[col] = _canonicalize_category(col, val, meta["allowed_values"])

    # Preserve non-PII optional counselor_notes only as optional local metadata if present
    if "counselor_notes" in clean_input and clean_input["counselor_notes"] is not None:
        normalized["counselor_notes"] = str(clean_input["counselor_notes"])

    return pd.DataFrame([normalized])


def normalize_batch_payload(
    students: list[dict[str, Any]],
    horizon: HorizonType = "early",
    default_prefix: str = "BAT",
) -> pd.DataFrame:
    """Validate and normalize a non-empty list of student dicts into a clean DataFrame."""
    if not students:
        raise ValueError("قائمة الطلاب يجب أن تحتوي على سجل طالب واحد على الأقل.")
    frames = []
    for idx, item in enumerate(students, start=1):
        frame = normalize_student_payload(item, horizon=horizon, default_prefix=f"{default_prefix}-{idx:03d}")
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def _extract_pipeline_column_groups(model: Any) -> tuple[list[str], list[str]]:
    num_cols: list[str] = []
    cat_cols: list[str] = []
    named_steps = getattr(model, "named_steps", {})
    prep = named_steps.get("prep")
    if prep is not None and hasattr(prep, "transformers_"):
        for name, _trans, cols in prep.transformers_:
            if name == "num":
                num_cols = list(cols)
            elif name == "cat":
                cat_cols = list(cols)
    return num_cols, cat_cols


def prepare_model_dataframe(
    df: pd.DataFrame,
    model: Any,
    feature_cols: list[str],
    categorical_cols: list[str] | None = None,
) -> pd.DataFrame:
    """Return a copy with numeric features coerced to float (NaN on invalid strings) and categoricals cleanly normalized."""
    sanitized = df.copy()
    pipe_num, pipe_cat = _extract_pipeline_column_groups(model)
    cat_set = set(categorical_cols or pipe_cat)
    num_set = set(pipe_num) | (
        {"G1", "G2", "G3", "absences", "failures", "studytime"} - cat_set
    )
    if not pipe_num:
        num_set |= set(feature_cols) - cat_set

    for col in num_set:
        if col in sanitized.columns:
            sanitized[col] = pd.to_numeric(sanitized[col], errors="coerce")

    for col in cat_set:
        if col in sanitized.columns:
            sanitized[col] = sanitized[col].where(sanitized[col].isna(), sanitized[col].astype(str)).astype(object)
            # Arabic display values (e.g. from the Arabic sheet) -> machine.
            sanitized[col] = sanitized[col].map(
                lambda v, c=col: normalize_category_value(c, v) or v
            )

    return sanitized


def score_dataframe(df: pd.DataFrame, model: Any, feature_cols: list[str]) -> pd.DataFrame:
    missing = [c for c in feature_cols if c not in df.columns]
    if missing:
        raise ValueError("أعمدة مطلوبة مفقودة: " + "، ".join(
            FEATURE_LABELS_AR.get(c, c) for c in missing))
    scored = prepare_model_dataframe(df, model, feature_cols)
    if "student_id" not in scored.columns:
        scored.insert(0, "student_id", [f"STU-{i:04d}" for i in range(1, len(scored) + 1)])
    else:
        scored["student_id"] = scored["student_id"].astype(str)
    if len(scored) == 0:
        scored["risk_probability"] = pd.Series(dtype=float)
        scored["risk_percent"] = pd.Series(dtype=float)
        scored["risk_level"] = pd.Series(dtype=str)
        return scored

    X = scored[feature_cols]
    probs = model.predict_proba(X)[:, 1]
    scored["risk_probability"] = np.round(probs, 4)
    scored["risk_percent"] = np.round(probs * 100, 1)
    scored["risk_level"] = [classify_risk(float(p)) for p in probs]
    return scored


# ---------------------------------------------------------------------------
# Model-Driven Local Explainability Engine
# ---------------------------------------------------------------------------
def _map_transformed_to_original(
    trans_names: list[str], feature_cols: list[str], categorical_cols: list[str]
) -> list[str]:
    cat_sorted = sorted(categorical_cols, key=len, reverse=True)
    feat_set = set(feature_cols)
    mapped: list[str] = []
    for name in trans_names:
        if name.startswith("num__"):
            orig = name[5:]
            mapped.append(orig if orig in feat_set else name)
        elif name.startswith("cat__"):
            rest = name[5:]
            matched = None
            for c in cat_sorted:
                if rest.startswith(c + "_") or rest == c:
                    matched = c
                    break
            mapped.append(matched if matched is not None else rest)
        else:
            mapped.append(name)
    return mapped


def compute_local_attributions(
    df: pd.DataFrame,
    model: Any,
    feature_cols: list[str],
    categorical_cols: list[str],
) -> dict[str, Any]:
    """
    Compute exact per-student feature attributions from the fitted Scikit-learn Pipeline:
      - LogisticRegression: exact standardized log-odds contribution beta_j * z_j
        summed per original feature.
      - RandomForestClassifier / DecisionTreeClassifier: exact tree decision_path
        node probability deltas (Saabas decomposition) averaged across trees.
      - GradientBoostingClassifier / generic fallback: baseline-perturbation delta.
    """
    n_rows = len(df)
    if n_rows == 0:
        return {
            "orig_features": list(feature_cols),
            "contrib_matrix": np.zeros((0, len(feature_cols))),
            "base_value": 0.0,
            "unit_label": "المساهمة",
            "method_label": "لا يوجد",
        }

    prep = model.named_steps["prep"]
    clf = model.named_steps["clf"]
    sanitized_df = prepare_model_dataframe(df, model, feature_cols, categorical_cols)
    X_trans = prep.transform(sanitized_df[feature_cols])
    if hasattr(X_trans, "toarray"):
        X_trans = X_trans.toarray()
    X_trans = np.asarray(X_trans, dtype=float)

    trans_names = list(prep.get_feature_names_out())
    mapped_orig = _map_transformed_to_original(trans_names, feature_cols, categorical_cols)

    orig_features = list(feature_cols)
    orig_index = {f: idx for idx, f in enumerate(orig_features)}
    n_orig = len(orig_features)
    n_trans = X_trans.shape[1]
    trans_contribs = np.zeros((n_rows, n_trans), dtype=float)

    clf_name = type(clf).__name__
    if hasattr(clf, "coef_") and clf_name == "LogisticRegression":
        coefs = np.asarray(clf.coef_[0], dtype=float)
        trans_contribs = X_trans * coefs[None, :]
        base_value = float(clf.intercept_[0])
        unit_label = "مساهمة في لوغاريتم الأرجحية (معامل الانحدار × القيمة المعيارية)"
        method_label = "إسناد دقيق للانحدار اللوجستي (معامل الانحدار × القيمة المعيارية)"
    elif clf_name in ("RandomForestClassifier", "DecisionTreeClassifier", "ExtraTreesClassifier"):
        estimators = clf.estimators_ if hasattr(clf, "estimators_") else [clf]
        base_vals = []
        for est in estimators:
            t = est.tree_
            vals = t.value[:, 0, :]
            sums = vals.sum(axis=1)
            node_p = np.where(sums > 0, vals[:, 1] / sums, 0.0)
            base_vals.append(float(node_p[0]))
            dp = est.decision_path(X_trans)
            indptr, indices = dp.indptr, dp.indices
            for i in range(n_rows):
                nodes = indices[indptr[i] : indptr[i + 1]]
                if len(nodes) > 1:
                    parents = nodes[:-1]
                    children = nodes[1:]
                    np.add.at(trans_contribs[i], t.feature[parents], node_p[children] - node_p[parents])
        trans_contribs /= max(len(estimators), 1)
        base_value = float(np.mean(base_vals)) if base_vals else 0.5
        unit_label = "مساهمة في الاحتمال (تغيّر الاحتمال عبر مسار الشجرة)"
        method_label = f"إسناد دقيق عبر مسار القرار ({clf_name}) بمتوسط {len(estimators)} شجرة"
    else:
        baseline = np.median(X_trans, axis=0)
        base_probs = clf.predict_proba(X_trans)[:, 1]
        base_value = float(clf.predict_proba(baseline.reshape(1, -1))[0, 1])
        for j in range(n_trans):
            X_pert = X_trans.copy()
            X_pert[:, j] = baseline[j]
            pert_probs = clf.predict_proba(X_pert)[:, 1]
            trans_contribs[:, j] = base_probs - pert_probs
        unit_label = "تغيّر الاحتمال"
        method_label = f"إسناد بالاضطراب داخل النموذج ({clf_name})"

    orig_contribs = np.zeros((n_rows, n_orig), dtype=float)
    for j, orig_f in enumerate(mapped_orig):
        if orig_f in orig_index:
            orig_contribs[:, orig_index[orig_f]] += trans_contribs[:, j]

    return {
        "orig_features": orig_features,
        "contrib_matrix": orig_contribs,
        "base_value": base_value,
        "unit_label": unit_label,
        "method_label": method_label,
    }


def format_top_drivers(
    row: pd.Series,
    contrib_vec: np.ndarray,
    orig_features: list[str],
    top_k: int = 3,
) -> str:
    order = np.argsort(np.abs(contrib_vec))[::-1]
    parts = []
    for idx in order[:top_k]:
        feat = orig_features[idx]
        val = contrib_vec[idx]
        if abs(val) < 1e-4:
            continue
        raw_v = row.get(feat, None)
        raw_str = "—" if raw_v is None or pd.isna(raw_v) else category_value_label_ar(feat, raw_v)
        sign_tag = "يرفع المؤشر" if val > 0 else "يخفض المؤشر"
        parts.append(f"{FEATURE_LABELS_AR.get(feat, feat)}={raw_str} ({sign_tag} {val:+.2f})")
    return " | ".join(parts) if parts else "ملف متوازن"


def get_top_drivers_list(
    row: pd.Series,
    contrib_vec: np.ndarray,
    orig_features: list[str],
    unit_label: str = "المساهمة",
    method_label: str = "إسناد النموذج",
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Return structured localized DriverAttribution objects for API & UI rendering."""
    order = np.argsort(np.abs(contrib_vec))[::-1]
    drivers: list[dict[str, Any]] = []
    for idx in order:
        if len(drivers) >= top_k:
            break
        feat = orig_features[idx]
        val = float(contrib_vec[idx])
        if abs(val) < 1e-4 and len(drivers) > 0:
            continue
        raw_v = row.get(feat, None)
        if pd.isna(raw_v):
            clean_raw: Any = "—"
        elif isinstance(raw_v, (np.integer,)):
            clean_raw = int(raw_v)
        elif isinstance(raw_v, (np.floating,)):
            clean_raw = float(raw_v)
        else:
            clean_raw = raw_v

        drivers.append(
            {
                "feature": feat,
                "label_ar": FEATURE_LABELS_AR.get(feat, feat),
                "label_en": FEATURE_LABELS_EN.get(feat, feat),
                "raw_value": clean_raw,
                "contribution": round(val, 4),
                "direction": "increases_risk" if val >= 0 else "protective",
                "attribution_unit": unit_label,
                "attribution_method": method_label,
            }
        )
    return drivers


# ---------------------------------------------------------------------------
# Excel & Template Helpers
# ---------------------------------------------------------------------------
def build_excel_report(
    export_df: pd.DataFrame,
    scored_df: pd.DataFrame,
    active_info: dict[str, Any],
    recs_export_df: pd.DataFrame,
) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        export_df.to_excel(writer, sheet_name="درجات_خطورة_الطلاب", index=False)

        risk_sum = (
            scored_df["risk_level"]
            .value_counts()
            .reindex(["High", "Medium", "Low"], fill_value=0)
            .reset_index()
        )
        risk_sum.columns = ["مستوى_الخطورة", "عدد_الطلاب"]
        risk_sum["مستوى_الخطورة"] = risk_sum["مستوى_الخطورة"].map(risk_label_ar)
        total_n = max(len(scored_df), 1)
        risk_sum["النسبة_المئوية"] = (risk_sum["عدد_الطلاب"] / total_n * 100).round(2)
        risk_sum.to_excel(writer, sheet_name="ملخص_الخطورة", index=False)

        metrics_tbl = (
            pd.DataFrame(active_info["metrics"])
            .T.reset_index()
            .rename(columns={"index": "النموذج"})
        )
        metrics_tbl["السيناريو"] = active_info["scenario"]
        metrics_tbl["النموذج_المختار"] = active_info["best_model"]
        metrics_tbl.to_excel(writer, sheet_name="مقاييس_النموذج", index=False)

        recs_export_df.to_excel(writer, sheet_name="التوصيات", index=False)
    return buffer.getvalue()


def _fallback_template_bytes(cols: list[str], default_df: pd.DataFrame, fmt: str) -> bytes:
    sub = default_df[[c for c in ["student_id"] + cols if c in default_df.columns]].head(30)
    if fmt == "csv":
        return sub.to_csv(index=False).encode("utf-8-sig")
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        sub.to_excel(writer, index=False)
    return buf.getvalue()
