"""Publication export + research abstract for سند (SANAD).

Builds an Arabic Excel workbook (openpyxl; CSV-zip fallback) summarising
the cohort, risk distribution, model metrics (test + CV + baselines),
fairness and threshold analysis with honest source notes, and a
template-based Arabic/English abstract from real system numbers.

Honesty rules: cohort numbers come only from records actually supplied /
fetched from the sheet; when no cohort is available the workbook and
abstract say so and fall back to the UCI reference metrics, clearly
labelled. No names/photos/emails/contacts ever enter the export.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from backend.core.academic_analytics import (
    _score_records,
    fairness_audit,
    model_evaluation,
)
from backend.core.arabic import canonicalize_record_keys
from backend.core.config import RISK_HIGH_CUTOFF, RISK_LOW_CUTOFF
from backend.core.ml_engine import load_default_data

_HORIZON_AR = {"early": "مبكر", "late": "متأخر"}
_BASELINE_AR = {
    "dummy_majority": "الفئة الأكثر شيوعًا",
    "absences_only": "قاعدة الغياب فقط",
    "g1_only": "قاعدة درجة الفترة الأولى فقط",
}
_MAX_COHORT = 2000


def _cohort_stats(records: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """Aggregate stats for a real cohort, or None when unavailable/empty.
    Risk = provided risk fields when present, else early-horizon scoring
    (defaults fill gaps — noted in the export)."""
    cohort = [canonicalize_record_keys(dict(r)) for r in (records or [])][:_MAX_COHORT]
    if not cohort:
        return None
    probs = _score_records(cohort)
    high = sum(1 for p in probs if p >= RISK_HIGH_CUTOFF)
    medium = sum(1 for p in probs if RISK_LOW_CUTOFF <= p < RISK_HIGH_CUTOFF)
    low = len(probs) - high - medium

    def _mean(field: str) -> float | None:
        values = pd.to_numeric(
            pd.Series([r.get(field) for r in cohort], dtype=object), errors="coerce"
        ).dropna()
        return round(float(values.mean()), 2) if len(values) else None

    return {
        "n": len(cohort),
        "high": high,
        "medium": medium,
        "low": low,
        "avg_risk_percent": round(float(np.mean(probs)) * 100, 1),
        "avg_absences": _mean("absences"),
        "avg_G1": _mean("G1"),
        "avg_G2": _mean("G2"),
        "records": cohort,
    }


def _reference_stats() -> dict[str, Any]:
    df = load_default_data()
    probs = _score_records(df.to_dict(orient="records"))
    high = sum(1 for p in probs if p >= RISK_HIGH_CUTOFF)
    medium = sum(1 for p in probs if RISK_LOW_CUTOFF <= p < RISK_HIGH_CUTOFF)
    return {
        "n": int(len(df)),
        "at_risk": int(df["at_risk"].sum()) if "at_risk" in df.columns else None,
        "high": high,
        "medium": medium,
        "low": len(probs) - high - medium,
        "avg_risk_percent": round(float(np.mean(probs)) * 100, 1),
        "avg_absences": round(float(pd.to_numeric(df["absences"], errors="coerce").mean()), 2),
        "avg_G1": round(float(pd.to_numeric(df["G1"], errors="coerce").mean()), 2),
    }


def _pct(part: int, total: int) -> float:
    return round(part / total * 100, 1) if total else 0.0


def _workbook_sheets(
    records: list[dict[str, Any]] | None,
) -> list[tuple[str, list[str], list[list[Any]]]]:
    evaluation = model_evaluation()
    cohort = _cohort_stats(records)
    reference = _reference_stats()
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cohort_source_ar = (
        "الفوج الحالي من جدول البيانات (درجة خطورة مبكرة؛ القيم المرفقة "
        "بالسجل تُستخدم عند وجودها وإلا يُسجَّل النموذج مع تعبئة النواقص "
        "بالقيم الافتراضية)"
        if cohort
        else "غير متاح: لم تصل سجلات فوج حالي، فلا أرقام فوج في هذا التصدير"
    )

    # 1) ملخص_الفوج -------------------------------------------------------
    summary_rows: list[list[Any]] = [
        ["تاريخ التصدير", generated, "توقيت UTC"],
        ["مصدر بيانات الفوج", "متاح" if cohort else "غير متاح", cohort_source_ar],
    ]
    if cohort:
        summary_rows += [
            ["عدد طلاب الفوج الحالي", cohort["n"], cohort_source_ar],
            ["خطورة عالية (عدد)", cohort["high"], f"{_pct(cohort['high'], cohort['n'])}٪ من الفوج"],
            ["خطورة متوسطة (عدد)", cohort["medium"], f"{_pct(cohort['medium'], cohort['n'])}٪ من الفوج"],
            ["خطورة منخفضة (عدد)", cohort["low"], f"{_pct(cohort['low'], cohort['n'])}٪ من الفوج"],
            ["متوسط نسبة الخطورة ٪", cohort["avg_risk_percent"], "تنبؤ مبكر"],
            ["متوسط أيام الغياب", cohort["avg_absences"] if cohort["avg_absences"] is not None else "غير متاح", "من سجلات الفوج"],
            ["متوسط درجة الفترة الأولى (من 20)", cohort["avg_G1"] if cohort["avg_G1"] is not None else "غير متاح", "من سجلات الفوج"],
            ["متوسط درجة الفترة الثانية (من 20)", cohort["avg_G2"] if cohort["avg_G2"] is not None else "غير متاح", "يظهر عند إدخالها"],
        ]
    summary_rows += [
        ["حجم العينة المرجعية UCI", reference["n"], "بيانات مرجعية ليست بيانات مدرسة فعلية"],
        ["المعرّضون للتعثر في المرجع (G3<10)", reference["at_risk"], f"{_pct(reference['at_risk'] or 0, reference['n'])}٪ من المرجع"],
        ["متوسط الغياب في المرجع", reference["avg_absences"], "UCI"],
        ["متوسط درجة الفترة الأولى في المرجع", reference["avg_G1"], "UCI"],
    ]

    # 2) توزيع_الخطورة ----------------------------------------------------
    if cohort:
        risk_rows = [
            [label, count, _pct(count, cohort["n"]), "الفوج الحالي — تنبؤ مبكر"]
            for label, count in (
                ("عالية (65٪ فأكثر)", cohort["high"]),
                ("متوسطة (35٪ إلى أقل من 65٪)", cohort["medium"]),
                ("منخفضة (أقل من 35٪)", cohort["low"]),
            )
        ]
    else:
        risk_rows = [
            [label, count, _pct(count, reference["n"]),
             "العينة المرجعية UCI — تنبؤ مبكر (لا فوج حالي متاح)"]
            for label, count in (
                ("عالية (65٪ فأكثر)", reference["high"]),
                ("متوسطة (35٪ إلى أقل من 65٪)", reference["medium"]),
                ("منخفضة (أقل من 35٪)", reference["low"]),
            )
        ]

    # 3) مقاييس_النموذج ---------------------------------------------------
    metric_headers = [
        "الأفق", "النموذج/خط الأساس", "النوع", "الدقة", "الدقة الإيجابية",
        "الاستدعاء", "F1", "ROC-AUC", "ملاحظة",
    ]
    metric_rows: list[list[Any]] = []
    for horizon in ("early", "late"):
        models = evaluation["horizons"][horizon]["models"]
        cv_models = evaluation["cross_validation"]["horizons"][horizon]["models"]
        for key, model in models.items():
            metric_rows.append([
                _HORIZON_AR[horizon], model["label_ar"], "اختبار محتجز",
                model["accuracy"], model["precision"], model["recall"],
                model["f1"], model["roc_auc"],
                f"تقسيم طبقي بذرة 42، اختبار n={evaluation['test_n']}، عتبة 0.5",
            ])
            cv = cv_models[key]
            ci = cv["bootstrap_ci"]
            metric_rows.append([
                _HORIZON_AR[horizon], model["label_ar"], "تحقق متقاطع 5 طيات",
                f"{cv['metrics']['accuracy']['mean']} ± {cv['metrics']['accuracy']['std']}",
                f"{cv['metrics']['precision']['mean']} ± {cv['metrics']['precision']['std']}",
                f"{cv['metrics']['recall']['mean']} ± {cv['metrics']['recall']['std']}",
                f"{cv['metrics']['f1']['mean']} ± {cv['metrics']['f1']['std']}",
                f"{cv['metrics']['roc_auc']['mean']} ± {cv['metrics']['roc_auc']['std']}",
                (
                    f"فترة ثقة 95٪ bootstrap: AUC [{ci['roc_auc']['low']}، "
                    f"{ci['roc_auc']['high']}]، F1 [{ci['f1']['low']}، {ci['f1']['high']}]"
                ),
            ])
        for key, baseline in evaluation["baselines"]["horizons"][horizon].items():
            lift = baseline["lift_vs_best_model"]["best_model_lift"]
            metric_rows.append([
                _HORIZON_AR[horizon], _BASELINE_AR.get(key, key), "خط أساس — اختبار محتجز",
                baseline["accuracy"], baseline["precision"], baseline["recall"],
                baseline["f1"], baseline["roc_auc"],
                (
                    f"{baseline['rule_ar']} تقدّم أفضل نموذج عليه: "
                    f"AUC +{lift['roc_auc']}، F1 +{lift['f1']}"
                ),
            ])

    # 4) العدالة ----------------------------------------------------------
    fairness = fairness_audit(cohort["records"] if cohort else None)
    fairness_rows: list[list[Any]] = []
    for group in fairness["groups"]:
        for category in group["categories"]:
            fairness_rows.append([
                group["label_ar"], category["label_ar"], category["n"],
                category["high_risk_count"],
                round(category["high_risk_rate"] * 100, 1),
                group["disparity_ratio"] if group["disparity_ratio"] is not None else "غير معرّفة",
                group["flag_ar"] or "لا تنبيه",
                fairness["source_ar"],
            ])

    # 5) تحليل_العتبة -----------------------------------------------------
    threshold_rows: list[list[Any]] = []
    for horizon in ("early", "late"):
        sweep = evaluation["threshold_sweep"]["horizons"][horizon]
        for row in sweep["rows"]:
            threshold_rows.append([
                _HORIZON_AR[horizon], sweep["primary_model_label_ar"],
                row["threshold"], row["tp"], row["fp"], row["fn"], row["tn"],
                row["missed_at_risk"], row["false_alarms"],
                row["precision"], row["recall"], row["f1"],
            ])
        threshold_rows.append([
            _HORIZON_AR[horizon], sweep["primary_model_label_ar"],
            "النطاق المقترح", "", "", "", "", "", "", "", "", "",
        ])
        threshold_rows.append([sweep["recommended_range_ar"]] + [""] * 11)

    # 6) ملاحظات_منهجية ---------------------------------------------------
    notes_rows = [
        ["مصدر بيانات النموذج", evaluation["dataset"]["note_ar"]],
        ["طريقة التقييم", evaluation["method_ar"]],
        ["التحقق المتقاطع وفترات الثقة", evaluation["cross_validation"]["note_ar"]],
        ["خطوط الأساس", evaluation["baselines"]["note_ar"]],
        ["تحليل العتبة", evaluation["threshold_sweep"]["note_ar"]],
        ["العدالة", fairness["method_ar"] + " المصدر: " + fairness["source_ar"]],
        ["بيانات الفوج", cohort_source_ar],
        ["الخصوصية", "لا أسماء ولا صور ولا بريد ولا جهات اتصال ولا فصل في هذا التصدير؛ أرقام مجمعة فقط."],
        ["حدود التفسير", "درجة الخطورة مؤشر احتمالي مساند للقرار التربوي لا حكم نهائي؛ الارتباطات ليست سببية، وأداء العينة المرجعية يحتاج تحققًا محليًا قبل التعميم على أي مدرسة."],
        ["عتبات الإنتاج", "خطورة متوسطة من 0.35 وعالية من 0.65؛ تحليل العتبة في هذا الملف لا يغيّرها."],
    ]

    return [
        ("ملخص_الفوج", ["المؤشر", "القيمة", "المصدر/ملاحظة"], summary_rows),
        ("توزيع_الخطورة", ["مستوى الخطورة", "العدد", "النسبة ٪", "المصدر"], risk_rows),
        ("مقاييس_النموذج", metric_headers, metric_rows),
        ("العدالة",
         ["السمة", "الفئة", "العدد", "خطورة عالية (عدد)", "معدل الخطورة العالية ٪",
          "نسبة التفاوت", "تنبيه", "المصدر"],
         fairness_rows),
        ("تحليل_العتبة",
         ["الأفق", "النموذج الأساسي", "العتبة", "TP", "FP", "FN", "TN",
          "مُفوَّتون معرّضون", "إنذارات كاذبة", "الدقة الإيجابية", "الاستدعاء", "F1"],
         threshold_rows),
        ("ملاحظات_منهجية", ["الموضوع", "الملاحظة"], notes_rows),
    ]


def publication_export(
    records: list[dict[str, Any]] | None,
) -> tuple[bytes, str, str]:
    """Return (file_bytes, filename_ar, media_type). Excel via openpyxl
    when available, else a zip of Arabic CSV sheets."""
    sheets = _workbook_sheets(records)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, headers, rows in sheets:
                text = io.StringIO()
                writer = csv.writer(text)
                writer.writerow(headers)
                writer.writerows(rows)
                archive.writestr(f"{name}.csv", "\ufeff" + text.getvalue())
        return buffer.getvalue(), f"سند-تصدير-للنشر-{stamp}.zip", "application/zip"

    workbook = Workbook()
    workbook.remove(workbook.active)
    header_fill = PatternFill("solid", fgColor="102B55")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    for name, headers, rows in sheets:
        sheet = workbook.create_sheet(title=name[:31])
        sheet.sheet_view.rightToLeft = True
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.freeze_panes = "A2"
        widths = [18] * len(headers)
        for row in [headers, *rows]:
            for index, value in enumerate(row):
                widths[index] = max(widths[index], min(len(str(value)) + 2, 60))
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        for row_cells in sheet.iter_rows(min_row=2):
            for cell in row_cells:
                cell.alignment = Alignment(vertical="center", wrap_text=True)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return (
        buffer.getvalue(),
        f"سند-تصدير-للنشر-{stamp}.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _abstract_numbers(
    records: list[dict[str, Any]] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    evaluation = model_evaluation()
    cohort = _cohort_stats(records)
    numbers: dict[str, Any] = {
        "reference_n": evaluation["dataset"]["n"],
        "test_n": evaluation["test_n"],
        "seed": evaluation["seed"],
        "cohort_available": cohort is not None,
        "cohort_n": cohort["n"] if cohort else None,
        "cohort_high_risk": cohort["high"] if cohort else None,
        "cohort_medium_risk": cohort["medium"] if cohort else None,
        "cohort_low_risk": cohort["low"] if cohort else None,
    }
    for horizon in ("early", "late"):
        primary = evaluation["horizons"][horizon]["primary_model"]
        model = evaluation["horizons"][horizon]["models"][primary]
        cv = evaluation["cross_validation"]["horizons"][horizon]["models"][primary]
        numbers[f"{horizon}_primary_model"] = primary
        numbers[f"{horizon}_roc_auc"] = model["roc_auc"]
        numbers[f"{horizon}_f1"] = model["f1"]
        numbers[f"{horizon}_recall"] = model["recall"]
        numbers[f"{horizon}_cv_roc_auc_mean"] = cv["metrics"]["roc_auc"]["mean"]
        numbers[f"{horizon}_cv_roc_auc_std"] = cv["metrics"]["roc_auc"]["std"]
        numbers[f"{horizon}_auc_ci_low"] = cv["bootstrap_ci"]["roc_auc"]["low"]
        numbers[f"{horizon}_auc_ci_high"] = cv["bootstrap_ci"]["roc_auc"]["high"]
        for key, baseline in evaluation["baselines"]["horizons"][horizon].items():
            numbers[f"{horizon}_baseline_{key}_roc_auc"] = baseline["roc_auc"]
    return numbers, cohort


def _polish_abstract(
    abstract_ar: str, abstract_en: str, numbers: dict[str, Any]
) -> tuple[str, str, bool]:
    """Optional Gemini polish via the existing pdf_reports caller. The
    polished text is accepted only if every key AUC/F1 figure survives
    verbatim; otherwise the template text stands."""
    try:
        from backend.core.pdf_reports import _call_gemini
    except Exception:
        return abstract_ar, abstract_en, False
    prompt = (
        "حسّن صياغة الملخصين التاليين أكاديميًا دون تغيير أي رقم أو إضافة "
        "أي ادعاء جديد، وأعد JSON صالحًا فقط بالمفتاحين abstract_ar و"
        "abstract_en.\n"
        f"الملخص العربي:\n{abstract_ar}\n\nEnglish abstract:\n{abstract_en}"
    )
    text = _call_gemini(prompt)
    if not text:
        return abstract_ar, abstract_en, False
    try:
        import json
        import re

        cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
        data = json.loads(cleaned)
        polished_ar = str(data.get("abstract_ar") or "").strip()
        polished_en = str(data.get("abstract_en") or "").strip()
    except Exception:
        return abstract_ar, abstract_en, False
    required = [
        f"{numbers['early_roc_auc']:.3f}", f"{numbers['late_roc_auc']:.3f}",
        f"{numbers['early_f1']:.3f}", f"{numbers['late_f1']:.3f}",
    ]
    if not polished_ar or not polished_en:
        return abstract_ar, abstract_en, False
    if not all(value in polished_ar and value in polished_en for value in required):
        return abstract_ar, abstract_en, False
    return polished_ar, polished_en, True


def research_abstract(
    records: list[dict[str, Any]] | None, polish: bool = False
) -> dict[str, Any]:
    """Template-based Arabic/English abstract from real system numbers.
    Cohort counts appear only when a real cohort was supplied/fetched."""
    numbers, cohort = _abstract_numbers(records)
    if cohort:
        cohort_ar = (
            f"وعلى الفوج الحالي المكوّن من {cohort['n']} طالبًا صُنّف "
            f"{cohort['high']} طالبًا بخطورة عالية و{cohort['medium']} بخطورة "
            f"متوسطة و{cohort['low']} بخطورة منخفضة بالتنبؤ المبكر. "
        )
        cohort_en = (
            f"On the current cohort of {cohort['n']} students, the early "
            f"model classified {cohort['high']} as high risk, "
            f"{cohort['medium']} as medium risk and {cohort['low']} as low "
            "risk. "
        )
    else:
        cohort_ar = (
            "ولم تتوفر بيانات فوج حالي وقت إعداد هذا الملخص، فالأرقام التالية "
            "من العينة المرجعية فقط. "
        )
        cohort_en = (
            "No current-cohort data were available when this abstract was "
            "generated, so the figures below come from the reference sample "
            "only. "
        )
    abstract_ar = (
        "يقدّم هذا العمل «سند»، نظامًا عربيًا لنجاح الطلاب والإنذار المبكر "
        "يقدّر احتمال تعثر الطالب من مؤشرات قابلة للقياس ويحوّله إلى خطط "
        "تحسين مؤصلة وتقارير شهرية قابلة للتحقق، مع تفسير محلي لعوامل "
        "الخطورة وتدقيق عدالة ومراقبة انحراف البيانات وخصوصية صارمة "
        "بمعرّفات مجهّلة. دُرّب نموذجان (الانحدار اللوجستي والغابة "
        f"العشوائية) على بيانات UCI لأداء الطلاب (n={numbers['reference_n']}؛ "
        "Cortez & Silva، 2008) بهدف درجة نهائية أقل من 10 من 20، وقُيّما "
        f"بتقسيم طبقي ثابت البذرة (اختبار n={numbers['test_n']}) وتحقق "
        "متقاطع من 5 طيات مع فترات ثقة bootstrap. حقق النموذج الأساسي "
        f"المبكر ROC-AUC قدره {numbers['early_roc_auc']:.3f} وF1 قدره "
        f"{numbers['early_f1']:.3f} واستدعاء {numbers['early_recall']:.3f}، "
        f"والمتأخر ROC-AUC قدره {numbers['late_roc_auc']:.3f} وF1 قدره "
        f"{numbers['late_f1']:.3f} واستدعاء {numbers['late_recall']:.3f}، "
        "متفوقًا على خطوط أساس بسيطة (الفئة الأكثر شيوعًا وقاعدة الغياب فقط "
        f"وقاعدة درجة الفترة الأولى فقط، AUC {numbers['early_baseline_g1_only_roc_auc']:.3f} "
        f"مبكرًا). {cohort_ar}"
        "تؤكد النتائج أن الإنذار المبكر الاحتمالي، مقترنًا بمراجعة بشرية "
        "وتدقيق عدالة وانحراف، يمكن أن يوجّه التدخل التربوي في وقته؛ غير أن "
        "العينة المرجعية ليست بيانات مدرسة فعلية، فيلزم تحقق محلي قبل أي "
        "تعميم."
    )
    abstract_en = (
        "This work presents SANAD, an Arabic student-success and "
        "early-warning system that estimates each student's risk of "
        "academic difficulty from measurable indicators and turns it into "
        "evidence-grounded improvement plans and verifiable monthly "
        "reports, with local risk explanations, fairness auditing, data-"
        "drift monitoring and strict privacy through anonymized "
        "identifiers. Two models (logistic regression and random forest) "
        f"were trained on the UCI Student Performance data "
        f"(n={numbers['reference_n']}; Cortez & Silva, 2008), targeting a "
        "final grade below 10/20, and evaluated with a fixed-seed "
        f"stratified split (test n={numbers['test_n']}) and 5-fold "
        "cross-validation with bootstrap confidence intervals. The "
        f"primary early model reached ROC-AUC {numbers['early_roc_auc']:.3f}, "
        f"F1 {numbers['early_f1']:.3f} and recall "
        f"{numbers['early_recall']:.3f}; the late model reached ROC-AUC "
        f"{numbers['late_roc_auc']:.3f}, F1 {numbers['late_f1']:.3f} and "
        f"recall {numbers['late_recall']:.3f}, outperforming simple "
        "baselines (majority class, absences-only and first-period-grade-"
        f"only rules; early AUC {numbers['early_baseline_g1_only_roc_auc']:.3f}). "
        f"{cohort_en}"
        "The results indicate that probabilistic early warning, combined "
        "with human review and fairness/drift auditing, can direct timely "
        "educational intervention; however, the reference sample is not "
        "real school data, so local validation is required before any "
        "generalization."
    )
    ai_polished = False
    if polish:
        abstract_ar, abstract_en, ai_polished = _polish_abstract(
            abstract_ar, abstract_en, numbers
        )
    return {
        "abstract_ar": abstract_ar,
        "abstract_en": abstract_en,
        "keywords_ar": [
            "الإنذار المبكر", "نجاح الطلاب", "التعلم الآلي", "التنبؤ بالتعثر",
            "تفسير النموذج", "عدالة الخوارزميات", "انحراف البيانات", "خصوصية الطلاب",
        ],
        "keywords_en": [
            "early warning", "student success", "machine learning",
            "at-risk prediction", "model explainability",
            "algorithmic fairness", "data drift", "student privacy",
        ],
        "numbers": numbers,
        "ai_polished": ai_polished,
        "source_ar": (
            "أرقام النموذج من العينة المرجعية UCI؛ أرقام الفوج "
            + ("من الفوج الحالي المزود/المجلوب من جدول البيانات."
               if cohort else "غير متاحة وقت الإعداد ولم تُخترع.")
        ),
    }
