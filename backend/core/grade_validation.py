"""Grade-entry verification (التحقق من إدخال الدرجات) — pure, stdlib-only logic.

Single source of truth for the rules enforced BOTH in the UI
(StudentEntryPage grade panel) and server-side in POST /subject-grades,
so a direct API call cannot bypass what the confirmation modal checks:

1. Range: ``grade_percent`` must be a finite number in [0, 100]. When the
   subject is graded out of a different maximum, the caller may also send
   ``grade_raw`` + ``subject_max``; the raw grade must lie in
   [0, subject_max] and the derived percent must match ``grade_percent``
   (within rounding), otherwise the entry is rejected as inconsistent.
2. Source/reference is required (``source_reference``, aliases ``source`` /
   ``reference``): where the grade came from (كشف درجات، اختبار بتاريخ…).
3. Duplicate detection: an existing row for the same student + subject +
   month/term. Re-entering the identical grade is rejected; overwriting
   with a different grade needs ``confirm_duplicate=True`` + a reason.
4. Sudden jump: |new - previous term| > 25 percentage points for the same
   subject is flagged and needs a written ``confirm_reason``.
5. Double-check: ``confirmed=True`` is required — the UI sets it only from
   the confirmation-summary modal, never from the raw form submit.

This module never touches the network or the sheet: callers pass the
existing rows (current term + previous term) they fetched, which keeps the
logic unit-testable without FastAPI/pandas (tests/test_grade_validation.py).
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable, Mapping

JUMP_THRESHOLD_POINTS = 25.0
MIN_SOURCE_LEN = 3
MIN_REASON_LEN = 3
# grade_percent may be rounded to a whole number by the UI.
_RAW_PERCENT_TOLERANCE = 0.6

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def normalize_subject(value: Any) -> str:
    """Canonical subject key for duplicate/jump matching.

    Collapses whitespace, case-folds Latin, and strips Arabic diacritics /
    tatweel so «الرياضيات» and « الرياضيات » (or a vocalised spelling)
    match the same stored row instead of slipping past as a new subject.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(
        ch for ch in text
        if unicodedata.category(ch) != "Mn" and ch != "ـ"  # diacritics, tatweel
    )
    return " ".join(text.split()).casefold()


def previous_month(month: str) -> str:
    """'2026-01' -> '2025-12'; returns '' for a malformed month."""
    if not _MONTH_RE.match(str(month or "")):
        return ""
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{mon - 1:02d}"


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _row_grade(row: Mapping[str, Any]) -> float | None:
    for key in ("grade_percent", "grade", "percent"):
        number = _as_float(row.get(key))
        if number is not None:
            return number
    return None


def _find_subject_row(
    rows: Iterable[Mapping[str, Any]], student_id: str, subject_key: str,
    month: str,
) -> dict[str, Any] | None:
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("student_id") or student_id).strip() != student_id:
            continue
        if month and str(row.get("month") or month).strip() != month:
            continue
        if normalize_subject(row.get("subject")) == subject_key:
            return dict(row)
    return None


def validate_grade_entry(
    entry: Mapping[str, Any],
    existing_rows: Iterable[Mapping[str, Any]] = (),
    previous_rows: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Validate one grade entry against the rules above.

    ``existing_rows``: stored grades for the same student + month/term.
    ``previous_rows``: stored grades for the same student + previous term
    (used only for the sudden-jump check).

    Returns a dict: ``ok`` (bool), ``errors`` [{code, message_ar}],
    ``flags`` [codes that were raised and confirmed], ``duplicate``
    (existing row summary or None), ``jump`` ({previous_grade_percent,
    delta_points} or None), and the normalised ``grade_percent`` /
    ``source_reference`` the caller should persist.
    """
    errors: list[dict[str, str]] = []
    flags: list[str] = []

    def fail(code: str, message_ar: str) -> None:
        errors.append({"code": code, "message_ar": message_ar})

    student_id = str(entry.get("student_id") or "").strip()
    month = str(entry.get("month") or "").strip()
    subject = " ".join(str(entry.get("subject") or "").split())
    subject_key = normalize_subject(subject)
    source = " ".join(
        str(
            entry.get("source_reference")
            or entry.get("source")
            or entry.get("reference")
            or ""
        ).split()
    )
    reason = " ".join(str(entry.get("confirm_reason") or "").split())
    grade_percent = _as_float(entry.get("grade_percent"))
    grade_raw = _as_float(entry.get("grade_raw"))
    subject_max = _as_float(entry.get("subject_max"))

    if not student_id:
        fail("STUDENT_REQUIRED", "معرّف الطالب مطلوب لإدخال الدرجة.")
    if not _MONTH_RE.match(month):
        fail("MONTH_INVALID", "الشهر/الفترة يجب أن يكون بصيغة YYYY-MM (مثال: 2026-12).")
    if not subject:
        fail("SUBJECT_REQUIRED", "اسم المادة مطلوب.")

    # --- Range: 0-100 percent, or raw grade against the subject maximum ---
    if grade_percent is None:
        fail("GRADE_REQUIRED", "أدخل الدرجة كنسبة مئوية بين 0 و100.")
    elif not 0.0 <= grade_percent <= 100.0:
        fail(
            "GRADE_OUT_OF_RANGE",
            f"الدرجة {grade_percent:g}% خارج النطاق المسموح (من 0 إلى 100).",
        )
    if (grade_raw is None) != (subject_max is None):
        fail(
            "SUBJECT_MAX_INCOMPLETE",
            "عند إدخال الدرجة الخام يجب ذكر النهاية العظمى للمادة معها.",
        )
    elif grade_raw is not None and subject_max is not None:
        if subject_max <= 0:
            fail("SUBJECT_MAX_INVALID", "النهاية العظمى للمادة يجب أن تكون أكبر من صفر.")
        elif not 0.0 <= grade_raw <= subject_max:
            fail(
                "GRADE_OUT_OF_RANGE",
                f"الدرجة الخام {grade_raw:g} خارج نطاق المادة "
                f"(من 0 إلى {subject_max:g}).",
            )
        elif grade_percent is not None:
            derived = grade_raw / subject_max * 100.0
            if abs(derived - grade_percent) > _RAW_PERCENT_TOLERANCE:
                fail(
                    "GRADE_INCONSISTENT",
                    f"النسبة المئوية لا تطابق الدرجة الخام: "
                    f"{grade_raw:g} من {subject_max:g} تساوي {derived:.1f}% "
                    f"وليس {grade_percent:g}%.",
                )

    # --- Required source/reference ---
    if len(source) < MIN_SOURCE_LEN:
        fail(
            "SOURCE_REQUIRED",
            "مصدر الدرجة/مرجعها مطلوب (مثال: كشف درجات ديسمبر، "
            "اختبار 12/12) حتى يمكن الرجوع إليه عند المراجعة.",
        )

    # --- Duplicate: same student + subject + term ---
    duplicate = None
    if student_id and subject_key and _MONTH_RE.match(month):
        existing = _find_subject_row(existing_rows, student_id, subject_key, month)
        if existing is not None:
            existing_grade = _row_grade(existing)
            duplicate = {
                "subject": existing.get("subject"),
                "month": month,
                "existing_grade_percent": existing_grade,
            }
            if (
                existing_grade is not None
                and grade_percent is not None
                and abs(existing_grade - grade_percent) < 1e-9
            ):
                fail(
                    "DUPLICATE_SAME_GRADE",
                    f"هذه الدرجة مسجلة بالفعل لهذا الطالب في «{subject}» "
                    f"لشهر {month} ({existing_grade:g}%)، فلا حاجة لإدخالها مرة أخرى.",
                )
            elif not entry.get("confirm_duplicate"):
                fail(
                    "DUPLICATE_NEEDS_CONFIRM",
                    f"توجد درجة مسجلة لهذا الطالب في «{subject}» لشهر {month}"
                    + (f" ({existing_grade:g}%)" if existing_grade is not None else "")
                    + ". تأكد أنك تريد استبدالها، واكتب سبب التصحيح.",
                )
            elif len(reason) < MIN_REASON_LEN:
                fail(
                    "CONFIRM_REASON_REQUIRED",
                    "استبدال درجة مسجلة يحتاج سببًا مكتوبًا للتصحيح.",
                )
            else:
                flags.append("DUPLICATE_CONFIRMED")

    # --- Sudden jump vs previous term ---
    jump = None
    if student_id and subject_key and grade_percent is not None:
        prev = _find_subject_row(previous_rows, student_id, subject_key, "")
        prev_grade = _row_grade(prev) if prev else None
        if prev_grade is not None:
            delta = grade_percent - prev_grade
            if abs(delta) > JUMP_THRESHOLD_POINTS:
                jump = {
                    "previous_grade_percent": prev_grade,
                    "delta_points": round(delta, 2),
                }
                if len(reason) < MIN_REASON_LEN:
                    fail(
                        "SUDDEN_JUMP_NEEDS_REASON",
                        f"تغيّر مفاجئ: الدرجة انتقلت من {prev_grade:g}% "
                        f"إلى {grade_percent:g}% (فرق {abs(delta):g} نقطة، "
                        f"أكثر من {JUMP_THRESHOLD_POINTS:g}). "
                        "راجع الرقم، واكتب سبب هذا التغيّر قبل الحفظ.",
                    )
                else:
                    flags.append("SUDDEN_JUMP_CONFIRMED")

    # --- Double-check confirmation (summary modal in the UI) ---
    if not entry.get("confirmed"):
        fail(
            "CONFIRMATION_REQUIRED",
            "يلزم مراجعة ملخص الدرجة وتأكيده قبل الحفظ (التحقق المزدوج).",
        )

    return {
        "ok": not errors,
        "errors": errors,
        "flags": flags,
        "duplicate": duplicate,
        "jump": jump,
        "grade_percent": grade_percent,
        "source_reference": source,
        "confirm_reason": reason,
        "subject": subject,
        "month": month,
        "student_id": student_id,
    }
