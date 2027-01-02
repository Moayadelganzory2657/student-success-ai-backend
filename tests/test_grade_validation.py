"""Grade-entry verification rules (backend/core/grade_validation.py).

Stdlib-only: the module under test has no FastAPI/pandas dependency, so
these run anywhere:  python3 -m unittest tests.test_grade_validation -v
(or pytest, if available).
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.grade_validation import (  # noqa: E402
    normalize_subject,
    previous_month,
    validate_grade_entry,
)


def entry(**overrides):
    base = {
        "student_id": "STU-1001",
        "month": "2026-12",
        "subject": "الرياضيات",
        "grade_percent": 80,
        "source_reference": "كشف درجات ديسمبر 2026",
        "confirmed": True,
    }
    base.update(overrides)
    return base


def codes(result):
    return [e["code"] for e in result["errors"]]


class RangeTests(unittest.TestCase):
    def test_valid_entry_passes(self):
        result = validate_grade_entry(entry())
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["flags"], [])

    def test_boundaries_0_and_100_pass(self):
        self.assertTrue(validate_grade_entry(entry(grade_percent=0))["ok"])
        self.assertTrue(validate_grade_entry(entry(grade_percent=100))["ok"])

    def test_above_100_and_below_0_rejected(self):
        self.assertIn("GRADE_OUT_OF_RANGE",
                      codes(validate_grade_entry(entry(grade_percent=101))))
        self.assertIn("GRADE_OUT_OF_RANGE",
                      codes(validate_grade_entry(entry(grade_percent=-1))))

    def test_non_numeric_and_nan_rejected(self):
        self.assertIn("GRADE_REQUIRED",
                      codes(validate_grade_entry(entry(grade_percent="ثمانون"))))
        self.assertIn("GRADE_REQUIRED",
                      codes(validate_grade_entry(entry(grade_percent=float("nan")))))
        self.assertIn("GRADE_REQUIRED",
                      codes(validate_grade_entry(entry(grade_percent=None))))

    def test_raw_grade_against_subject_max(self):
        # 36/40 = 90%
        ok = validate_grade_entry(
            entry(grade_percent=90, grade_raw=36, subject_max=40))
        self.assertTrue(ok["ok"], ok["errors"])
        # Raw above the subject maximum.
        over = validate_grade_entry(
            entry(grade_percent=100, grade_raw=41, subject_max=40))
        self.assertIn("GRADE_OUT_OF_RANGE", codes(over))
        # Percent inconsistent with raw/max.
        mismatch = validate_grade_entry(
            entry(grade_percent=80, grade_raw=36, subject_max=40))
        self.assertIn("GRADE_INCONSISTENT", codes(mismatch))
        # Raw without its maximum (or vice versa).
        incomplete = validate_grade_entry(entry(grade_raw=36))
        self.assertIn("SUBJECT_MAX_INCOMPLETE", codes(incomplete))


class SourceAndConfirmationTests(unittest.TestCase):
    def test_source_reference_required(self):
        for missing in ("", "  ", None, "أ"):
            result = validate_grade_entry(entry(source_reference=missing))
            self.assertIn("SOURCE_REQUIRED", codes(result), repr(missing))

    def test_source_aliases_accepted(self):
        for alias in ("source", "reference"):
            payload = entry()
            payload.pop("source_reference")
            payload[alias] = "اختبار 12/12/2026"
            self.assertTrue(validate_grade_entry(payload)["ok"], alias)

    def test_confirmation_required(self):
        self.assertIn("CONFIRMATION_REQUIRED",
                      codes(validate_grade_entry(entry(confirmed=False))))
        payload = entry()
        payload.pop("confirmed")
        self.assertIn("CONFIRMATION_REQUIRED", codes(validate_grade_entry(payload)))

    def test_bad_month_and_missing_subject(self):
        self.assertIn("MONTH_INVALID",
                      codes(validate_grade_entry(entry(month="2026-13"))))
        self.assertIn("SUBJECT_REQUIRED",
                      codes(validate_grade_entry(entry(subject=" "))))


EXISTING = [{
    "student_id": "STU-1001", "month": "2026-12",
    "subject": "الرياضيات", "grade_percent": 80,
}]


class DuplicateTests(unittest.TestCase):
    def test_same_grade_duplicate_rejected(self):
        result = validate_grade_entry(entry(), existing_rows=EXISTING)
        self.assertIn("DUPLICATE_SAME_GRADE", codes(result))
        self.assertEqual(result["duplicate"]["existing_grade_percent"], 80)

    def test_different_grade_needs_confirm_and_reason(self):
        changed = entry(grade_percent=85)
        self.assertIn("DUPLICATE_NEEDS_CONFIRM",
                      codes(validate_grade_entry(changed, existing_rows=EXISTING)))
        no_reason = entry(grade_percent=85, confirm_duplicate=True)
        self.assertIn("CONFIRM_REASON_REQUIRED",
                      codes(validate_grade_entry(no_reason, existing_rows=EXISTING)))
        confirmed = entry(
            grade_percent=85, confirm_duplicate=True,
            confirm_reason="تصحيح خطأ رصد في الكشف")
        result = validate_grade_entry(confirmed, existing_rows=EXISTING)
        self.assertTrue(result["ok"], result["errors"])
        self.assertIn("DUPLICATE_CONFIRMED", result["flags"])

    def test_other_subject_or_student_is_not_a_duplicate(self):
        other_subject = entry(subject="العلوم")
        self.assertTrue(
            validate_grade_entry(other_subject, existing_rows=EXISTING)["ok"])
        other_student = entry(student_id="STU-2002")
        self.assertTrue(
            validate_grade_entry(other_student, existing_rows=EXISTING)["ok"])

    def test_subject_spelling_variants_still_match(self):
        spaced = entry(subject="  الرياضيات  ", grade_percent=85)
        self.assertIn("DUPLICATE_NEEDS_CONFIRM",
                      codes(validate_grade_entry(spaced, existing_rows=EXISTING)))


PREVIOUS = [{
    "student_id": "STU-1001", "month": "2026-11",
    "subject": "الرياضيات", "grade_percent": 50,
}]


class JumpTests(unittest.TestCase):
    def test_jump_over_25_points_needs_reason(self):
        result = validate_grade_entry(
            entry(grade_percent=80), previous_rows=PREVIOUS)  # +30
        self.assertIn("SUDDEN_JUMP_NEEDS_REASON", codes(result))
        self.assertEqual(result["jump"]["previous_grade_percent"], 50)
        self.assertEqual(result["jump"]["delta_points"], 30)

    def test_jump_with_reason_passes_and_is_flagged(self):
        result = validate_grade_entry(
            entry(grade_percent=80, confirm_reason="تحسّن بعد خطة دعم مكثفة"),
            previous_rows=PREVIOUS)
        self.assertTrue(result["ok"], result["errors"])
        self.assertIn("SUDDEN_JUMP_CONFIRMED", result["flags"])

    def test_exactly_25_points_is_not_a_jump(self):
        result = validate_grade_entry(
            entry(grade_percent=75), previous_rows=PREVIOUS)  # +25
        self.assertTrue(result["ok"], result["errors"])
        self.assertIsNone(result["jump"])

    def test_sharp_drop_also_flagged(self):
        result = validate_grade_entry(
            entry(grade_percent=20), previous_rows=PREVIOUS)  # -30
        self.assertIn("SUDDEN_JUMP_NEEDS_REASON", codes(result))

    def test_no_previous_grade_no_jump(self):
        result = validate_grade_entry(entry(grade_percent=95), previous_rows=[])
        self.assertTrue(result["ok"], result["errors"])


class HelperTests(unittest.TestCase):
    def test_previous_month(self):
        self.assertEqual(previous_month("2026-12"), "2026-11")
        self.assertEqual(previous_month("2026-01"), "2025-12")
        self.assertEqual(previous_month("garbage"), "")

    def test_normalize_subject(self):
        self.assertEqual(normalize_subject("  Math "), "math")
        self.assertEqual(normalize_subject("الرِّياضِيَّات"),
                         normalize_subject("الرياضيات"))


if __name__ == "__main__":
    unittest.main()
