"""Regression: Cairo/Tajawal lack isolated presentation-form glyphs
(U+FE80..U+FEF4 isolated forms), so _shape must never emit them —
reportlab would render .notdef boxes in student PDF reports."""

from backend.core.pdf_reports import _fallback_text, _shape

# Isolated forms arabic-reshaper emits by default (letters table, col 0).
from arabic_reshaper.letters import LETTERS_ARABIC

ISOLATED = {forms[0] for forms in LETTERS_ARABIC.values() if forms[0]}


def test_shape_emits_no_isolated_presentation_forms():
    text = (
        "الطالبة في المدرسة، الأسرة والمعلم يتابعان الغياب والدرجات "
        "الأسبوعية. لأي شيء مسؤولية قراءة بيئة فئة آمنة أولى"
    )
    shaped = _shape(text)
    assert not (set(shaped) & ISOLATED), [
        hex(ord(c)) for c in set(shaped) & ISOLATED
    ]


def test_fallback_text_shaped_without_isolated_forms():
    text = _fallback_text(
        {"student_id": "STU-1001", "subject": "Math", "G1": 9,
         "absences": 4, "failures": 1},
        {"risk_level": "Medium", "risk_percent": 57.8},
        {},
        "2026-12",
    )
    shaped = _shape(text)
    assert not (set(shaped) & ISOLATED)
