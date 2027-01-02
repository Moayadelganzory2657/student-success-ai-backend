"""Result-sheet extraction for سند grade entry (استخراج نتيجة من ملف).

A staff member uploads a PDF/image of a student result sheet; Gemini reads
it server-side (GEMINI_API_KEY never leaves the server) and returns
structured fields for the entry form to pre-fill. Privacy rules:

- The uploaded file is processed in memory only — never written to disk,
  never stored in Sheets/Drive, never audit-logged with its content.
- Student names are stripped: the prompt forbids extracting them and
  ``sanitize_extraction`` drops every name-like key from the model output
  before anything reaches the caller. Only the anonymized student_id
  (if printed on the sheet) is returned.
- Nothing is saved by this module; a human reviews/confirms in the entry
  form and the normal grade-entry verification still applies on save.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any

import httpx

from backend.core.config import get_settings

MAX_EXTRACT_BYTES = 10 * 1024 * 1024  # 10 MB file cap (spec)

ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
}

# Magic-byte prefixes per mime family, so a renamed executable/text file
# cannot ride in on a spoofed Content-Type.
_MAGIC: dict[str, tuple[bytes, ...]] = {
    "application/pdf": (b"%PDF-",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),  # + "WEBP" at offset 8, checked below
    "image/heic": (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypmsf1"),
    "image/heif": (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypmsf1", b"ftyphevc"),
}

_NAME_KEYS = {
    "name", "student_name", "studentname", "full_name", "fullname",
    "الاسم", "اسم الطالب", "اسم_الطالب", "الطالب", "اسم",
}

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_STUDENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_]{0,63}$")


class ExtractionError(Exception):
    """Extraction failure carrying an HTTP status + Arabic message."""

    def __init__(self, status_code: int, error_code: str, message_ar: str):
        super().__init__(error_code)
        self.status_code = status_code
        self.error_code = error_code
        self.message_ar = message_ar


def mime_matches_content(mime_type: str, data: bytes) -> bool:
    prefixes = _MAGIC.get(mime_type)
    if not prefixes or not data:
        return False
    if mime_type == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime_type in ("image/heic", "image/heif"):
        return len(data) >= 12 and data[4:12] in prefixes
    return any(data.startswith(p) for p in prefixes)


_PROMPT = """أنت نظام استخراج بيانات من كشف نتيجة طالب (صورة أو PDF) لنظام سند.
استخرج الحقول التالية فقط وأعد JSON فقط بدون أي نص آخر:
{
  "student_id": "المعرّف/الكود المجهّل للطالب إن وُجد مطبوعًا وإلا null",
  "month": "شهر النتيجة بصيغة YYYY-MM إن أمكن تحديده وإلا null",
  "class_name": "الفصل/الصف إن وُجد وإلا null",
  "overall_percent": رقم النسبة المئوية العامة 0-100 أو null,
  "absences": رقم أيام الغياب أو null,
  "subjects": [
    {"subject": "اسم المادة", "grade_raw": الدرجة الخام أو null,
     "subject_max": الدرجة العظمى للمادة أو null,
     "grade_percent": النسبة المئوية 0-100 أو null,
     "confidence": ثقة الاستخراج لهذه المادة 0-1}
  ],
  "field_confidence": {"student_id": 0-1, "month": 0-1, "class_name": 0-1,
                       "overall_percent": 0-1, "absences": 0-1},
  "confidence": الثقة العامة 0-1,
  "missing_fields": ["أسماء الحقول غير الموجودة أو غير المقروءة"]
}
قواعد صارمة:
- ممنوع استخراج أو إرجاع اسم الطالب أو أي اسم شخص نهائيًا، حتى لو ظاهرًا في الكشف.
- لا تخترع أي قيمة؛ ما لا يُقرأ بوضوح اجعله null وأدرجه في missing_fields.
- الأرقام العربية المشرقية (٠١٢٣) حوّلها لأرقام غربية.
- grade_percent احسبها من grade_raw/subject_max فقط إن توفرا معًا."""


def _num(value: Any, lo: float, hi: float) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace("%", "").replace("٪", "").strip())
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return max(lo, min(hi, number))


def _confidence(value: Any) -> float | None:
    number = _num(value, 0.0, 1.0)
    return round(number, 3) if number is not None else None


def _text(value: Any, max_len: int = 128) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()[:max_len]
    return text or None


def _strip_name_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_name_keys(v)
            for k, v in value.items()
            if str(k).strip().lower() not in _NAME_KEYS
        }
    if isinstance(value, list):
        return [_strip_name_keys(v) for v in value]
    return value


def sanitize_extraction(raw: Any) -> dict[str, Any]:
    """Normalize model output into the entry-form contract.

    Drops name-like keys anywhere, clamps numbers, validates month/id
    shapes, derives grade_percent from raw/max when needed, and computes
    missing_fields server-side (merged with the model's own list).
    """
    data = _strip_name_keys(raw) if isinstance(raw, dict) else {}

    student_id = _text(data.get("student_id"), 64)
    if student_id and not _STUDENT_ID_RE.match(student_id):
        student_id = None
    month = _text(data.get("month"), 7)
    if month and not _MONTH_RE.match(month):
        month = None
    class_name = _text(data.get("class_name"), 64)
    overall = _num(data.get("overall_percent"), 0.0, 100.0)
    absences_raw = _num(data.get("absences"), 0.0, 366.0)
    absences = int(absences_raw) if absences_raw is not None else None

    subjects: list[dict[str, Any]] = []
    for item in (data.get("subjects") or [])[:30]:
        if not isinstance(item, dict):
            continue
        subject = _text(item.get("subject"))
        if not subject:
            continue
        grade_raw = _num(item.get("grade_raw"), 0.0, 100000.0)
        subject_max = _num(item.get("subject_max"), 0.0, 100000.0)
        grade_percent = _num(item.get("grade_percent"), 0.0, 100.0)
        if grade_percent is None and grade_raw is not None and subject_max:
            grade_percent = round(grade_raw / subject_max * 100, 2)
            grade_percent = max(0.0, min(100.0, grade_percent))
        subjects.append({
            "subject": subject,
            "grade_raw": grade_raw,
            "subject_max": subject_max,
            "grade_percent": grade_percent,
            "confidence": _confidence(item.get("confidence")),
        })

    field_confidence_in = data.get("field_confidence")
    field_confidence = {}
    if isinstance(field_confidence_in, dict):
        for key in ("student_id", "month", "class_name", "overall_percent", "absences"):
            conf = _confidence(field_confidence_in.get(key))
            if conf is not None:
                field_confidence[key] = conf

    fields = {
        "student_id": student_id,
        "month": month,
        "class_name": class_name,
        "overall_percent": overall,
        "absences": absences,
        "subjects": subjects,
    }
    missing = {k for k, v in fields.items() if v is None or v == []}
    model_missing = data.get("missing_fields")
    if isinstance(model_missing, list):
        missing |= {
            str(m).strip() for m in model_missing
            if str(m).strip() in fields and fields[str(m).strip()] in (None, [])
        }

    return {
        **fields,
        "confidence": _confidence(data.get("confidence")),
        "field_confidence": field_confidence,
        "missing_fields": sorted(missing),
    }


def extract_result_document(file_bytes: bytes, mime_type: str) -> dict[str, Any]:
    """Send the in-memory file to Gemini and return sanitized fields.

    Raises ExtractionError(503) when GEMINI_API_KEY is not configured and
    ExtractionError(502) when Gemini fails or returns unusable output.
    The file bytes are never persisted anywhere by this function.
    """
    settings = get_settings()
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        raise ExtractionError(
            503, "EXTRACTION_NOT_CONFIGURED",
            "استخراج النتيجة بالذكاء الاصطناعي غير مفعّل على الخادم بعد؛ أدخل الدرجات يدويًا.",
        )
    configured = settings.GEMINI_MODEL.strip() or "gemini-3.5-flash-lite"
    models = [
        m for m in [configured, "gemini-3.5-flash-lite", "gemini-3.6-flash",
                    "gemini-flash-latest"]
        if not m.startswith("gemini-2.")
    ]
    payload = {
        "contents": [{
            "parts": [
                {"text": _PROMPT},
                {"inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(file_bytes).decode("ascii"),
                }},
            ],
        }],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 4096,
            "responseMimeType": "application/json",
        },
    }
    response = None
    try:
        with httpx.Client(timeout=90.0) as client:
            for model in dict.fromkeys(models):
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent"
                )
                response = client.post(
                    url,
                    headers={"x-goog-api-key": api_key,
                             "Content-Type": "application/json"},
                    json=payload,
                )
                if response.status_code < 400:
                    break
    except Exception as exc:  # category only; never log key/file/body
        raise ExtractionError(
            502, "EXTRACTION_UPSTREAM_ERROR",
            "تعذر الاتصال بخدمة الاستخراج؛ حاول مرة أخرى أو أدخل الدرجات يدويًا.",
        ) from exc
    if response is None or response.status_code >= 400:
        raise ExtractionError(
            502, "EXTRACTION_UPSTREAM_ERROR",
            "تعذر استخراج النتيجة من الملف؛ حاول مرة أخرى أو أدخل الدرجات يدويًا.",
        )
    try:
        data = response.json()
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        parsed = json.loads(text)
    except Exception as exc:
        raise ExtractionError(
            502, "EXTRACTION_INVALID_OUTPUT",
            "لم نتمكن من قراءة نتيجة واضحة من هذا الملف؛ جرّب ملفًا أوضح أو أدخل الدرجات يدويًا.",
        ) from exc
    return sanitize_extraction(parsed)
