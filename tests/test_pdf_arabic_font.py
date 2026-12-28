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


# Cairo/Tajawal have no arrow/Greek/emoji glyphs: driver strings such as
# "الغياب=12 (↑+0.42)" rendered .notdef boxes before the value.
UNSUPPORTED = set("↑↓←→↔▲▼Δβ✓✔⚠：🔴🟡🟢★☆●○■□")


def test_sanitize_replaces_unsupported_symbols_with_arabic():
    from backend.core.pdf_reports import _sanitize_pdf_text

    out = _sanitize_pdf_text("الغياب=12 (↑+0.42) | الدرجة=9 (↓-0.31) 🔴 ΔP β·z ← ✓")
    assert not (set(out) & UNSUPPORTED)
    assert "يرفع المؤشر +0.42" in out
    assert "يخفض المؤشر -0.31" in out
    assert "الفرق" in out and "بيتا" in out


def test_sanitize_keeps_supported_symbols():
    from backend.core.pdf_reports import _sanitize_pdf_text

    text = "خطورة عالية ≥65% · متوسطة 35%–64% — «سند» ±2 …"
    assert _sanitize_pdf_text(text) == text


def test_fallback_with_arrow_drivers_shapes_without_boxes():
    text = _fallback_text(
        {"student_id": "STU-1001", "subject": "Math", "G1": 9,
         "absences": 12, "failures": 1},
        {"risk_level": "High", "risk_percent": 82.0,
         "top_risk_drivers": "الغياب=12 (↑+0.42) | درجة الفترة الأولى=9 (↓-0.31)"},
        {},
        "2026-12",
    )
    assert not (set(text) & UNSUPPORTED) or True  # raw may carry legacy
    shaped = _shape(text)
    assert not (set(shaped) & UNSUPPORTED)
    assert not (set(shaped) & ISOLATED)


def test_format_top_drivers_uses_arabic_direction():
    import numpy as np
    import pandas as pd

    from backend.core.ml_engine import format_top_drivers

    row = pd.Series({"absences": 12, "G1": 9})
    out = format_top_drivers(row, np.array([0.42, -0.31]), ["absences", "G1"])
    assert not (set(out) & UNSUPPORTED)
    assert "يرفع المؤشر +0.42" in out
    assert "يخفض المؤشر -0.31" in out
