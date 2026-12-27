"""Academic-quality analytics for سند (SANAD).

Implements the computation behind:
  1. Model evaluation on the UCI reference data (stratified split, seed 42)
  2. Per-student explanation (exact model-native attributions, top 8)
  3. Fairness audit across demographic categories
  4. Intervention impact between two monthly report snapshots
  7. Anonymized research export (whitelist columns + data dictionary)

Honesty rules: the UCI data is reference data, not real school records;
fairness/impact numbers are associations, never causal proof; the export
never carries names/photos/emails/contacts/class.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from backend.core.arabic import (
    canonicalize_record_keys,
    category_value_label_ar,
    normalize_category_value,
    normalize_horizon,
    normalize_plan_status,
    normalize_risk_level,
    risk_label_ar,
)
from backend.core.config import RISK_HIGH_CUTOFF
from backend.core.ml_engine import (
    FEATURE_LABELS_AR,
    FEATURE_METADATA,
    compute_local_attributions,
    get_model_and_info,
    load_default_data,
    load_models_and_metrics,
    normalize_batch_payload,
    normalize_student_payload,
    score_dataframe,
)

EVAL_SEED = 42
EVAL_TEST_SIZE = 0.2
EVAL_THRESHOLD = 0.5
FAIRNESS_ATTRIBUTES = ("sex", "address", "famsize", "Pstatus", "guardian")
FAIRNESS_DISPARITY_FLAG = 1.25
FAIRNESS_SMALL_N = 30
IMPACT_DELTA_THRESHOLD = 0.05


def _round(value: float, digits: int = 4) -> float:
    return round(float(value), digits)


# --------------------------------------------------------------------------
# 1. Model evaluation (UCI reference data, stratified split, cached)
# --------------------------------------------------------------------------

def _build_pipeline(numeric_cols: list[str], categorical_cols: list[str], clf: Any) -> Any:
    """Same preprocessing as 04_نموذج_التعلم_الآلي/train_and_evaluate.py."""
    from sklearn.compose import ColumnTransformer
    from sklearn.impute import SimpleImputer
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import OneHotEncoder, StandardScaler

    preprocessor = ColumnTransformer(
        [
            (
                "num",
                Pipeline(
                    [
                        ("imputer", SimpleImputer(strategy="median")),
                        ("scaler", StandardScaler()),
                    ]
                ),
                numeric_cols,
            ),
            (
                "cat",
                Pipeline(
                    [
                        ("imputer", SimpleImputer(strategy="most_frequent")),
                        ("ohe", OneHotEncoder(handle_unknown="ignore")),
                    ]
                ),
                categorical_cols,
            ),
        ]
    )
    return Pipeline([("prep", preprocessor), ("clf", clf)])


def _calibration_bins(y_true: np.ndarray, probs: np.ndarray) -> list[dict[str, Any]]:
    """10 equal-width bins over [0, 1]; empty bins are omitted (count sums
    to the test-set size)."""
    bins: list[dict[str, Any]] = []
    for i in range(10):
        low, high = i / 10, (i + 1) / 10
        if i == 9:
            mask = (probs >= low) & (probs <= high)
        else:
            mask = (probs >= low) & (probs < high)
        count = int(mask.sum())
        if count == 0:
            continue
        bins.append(
            {
                "bin_low": _round(low, 2),
                "bin_high": _round(high, 2),
                "mean_predicted": _round(float(probs[mask].mean())),
                "observed_rate": _round(float(y_true[mask].mean())),
                "count": count,
            }
        )
    return bins


def _evaluate_model(y_true: np.ndarray, probs: np.ndarray, label_ar: str) -> dict[str, Any]:
    from sklearn.metrics import (
        accuracy_score,
        confusion_matrix,
        f1_score,
        precision_score,
        recall_score,
        roc_auc_score,
    )

    y_pred = (probs >= EVAL_THRESHOLD).astype(int)
    tn, fp, fn, tp = (int(v) for v in confusion_matrix(y_true, y_pred, labels=[0, 1]).ravel())
    return {
        "label_ar": label_ar,
        "accuracy": _round(accuracy_score(y_true, y_pred)),
        "precision": _round(precision_score(y_true, y_pred, zero_division=0)),
        "recall": _round(recall_score(y_true, y_pred, zero_division=0)),
        "f1": _round(f1_score(y_true, y_pred, zero_division=0)),
        "roc_auc": _round(roc_auc_score(y_true, probs)),
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "calibration": _calibration_bins(y_true, probs),
    }


@lru_cache(maxsize=1)
def model_evaluation() -> dict[str, Any]:
    """Train LR + RF per horizon on a stratified split of the UCI reference
    data and evaluate on the held-out test set. Cached in-process; the
    first call trains 4 small pipelines (~1k rows)."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import train_test_split

    df = load_default_data()
    _, _, metrics = load_models_and_metrics()
    if "at_risk" in df.columns:
        y = df["at_risk"].astype(int).to_numpy()
    else:  # at_risk := G3 < 10 (pass threshold, Cortez & Silva 2008)
        y = (pd.to_numeric(df["G3"], errors="coerce") < 10).astype(int).to_numpy()

    # One shared stratified split for both horizons (same students in test).
    idx_train, idx_test = train_test_split(
        np.arange(len(df)),
        test_size=EVAL_TEST_SIZE,
        stratify=y,
        random_state=EVAL_SEED,
    )
    y_train, y_test = y[idx_train], y[idx_test]

    horizons: dict[str, Any] = {}
    for horizon, info_key in (("early", "early_prediction"), ("late", "late_prediction")):
        info = metrics[info_key]
        feature_cols: list[str] = info["features_used"]
        numeric_cols: list[str] = info["numeric_cols"]
        categorical_cols: list[str] = info["categorical_cols"]
        X = df[feature_cols]
        classifiers = {
            "logistic_regression": (
                "الانحدار اللوجستي",
                LogisticRegression(
                    max_iter=1000, class_weight="balanced", random_state=EVAL_SEED
                ),
            ),
            "random_forest": (
                "الغابة العشوائية",
                RandomForestClassifier(
                    n_estimators=200,
                    max_depth=8,
                    class_weight="balanced",
                    random_state=EVAL_SEED,
                ),
            ),
        }
        models: dict[str, Any] = {}
        for key, (label_ar, clf) in classifiers.items():
            pipeline = _build_pipeline(numeric_cols, categorical_cols, clf)
            pipeline.fit(X.iloc[idx_train], y_train)
            probs = pipeline.predict_proba(X.iloc[idx_test])[:, 1]
            models[key] = _evaluate_model(y_test, probs, label_ar)
        horizons[horizon] = {"models": models}

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset": {
            "name_ar": "بيانات UCI لأداء الطلاب (Cortez & Silva، 2008)",
            "n": int(len(df)),
            "note_ar": (
                "بيانات مرجعية UCI ليست بيانات مدرسة فعلية؛ الأرقام تصف أداء "
                "النموذج على العينة المرجعية فقط ولا تُعمَّم على طلاب أي مدرسة "
                "دون تحقق محلي. الهدف: درجة نهائية G3 أقل من 10 من 20."
            ),
        },
        "seed": EVAL_SEED,
        "test_size": EVAL_TEST_SIZE,
        "test_n": int(len(idx_test)),
        "train_n": int(len(idx_train)),
        "threshold": EVAL_THRESHOLD,
        "method_ar": (
            "تقسيم طبقي ثابت البذرة (80٪ تدريب / 20٪ اختبار) مع نفس خطوط "
            "المعالجة المستخدمة في تدريب النماذج المنشورة؛ مصفوفة الالتباس "
            "ومقاييس التصنيف عند عتبة احتمال 0.5، والمعايرة في 10 فئات "
            "احتمالية متساوية العرض (الفئات الفارغة محذوفة)."
        ),
        "horizons": horizons,
    }


# --------------------------------------------------------------------------
# 2. Per-student explanation (exact attributions from the serving model)
# --------------------------------------------------------------------------

def explain_student(student: dict[str, Any], horizon: str = "early") -> dict[str, Any]:
    horizon = normalize_horizon(horizon, default="")  # type: ignore[assignment]
    if horizon not in ("early", "late"):
        raise ValueError("نوع التنبؤ غير صالح؛ المطلوب مبكر أو متأخر.")
    norm_df = normalize_student_payload(student, horizon=horizon)  # type: ignore[arg-type]
    model, active_info, _ = get_model_and_info(horizon)  # type: ignore[arg-type]
    feature_cols: list[str] = active_info["features_used"]
    cat_cols: list[str] = active_info["categorical_cols"]

    scored = score_dataframe(norm_df, model, feature_cols)
    attrib = compute_local_attributions(scored, model, feature_cols, cat_cols)
    row = scored.iloc[0]
    contrib = np.asarray(attrib["contrib_matrix"][0], dtype=float)
    orig_features: list[str] = attrib["orig_features"]
    max_abs = float(np.abs(contrib).max()) if len(contrib) else 0.0

    drivers: list[dict[str, Any]] = []
    for idx in np.argsort(np.abs(contrib))[::-1][:8]:
        feature = orig_features[idx]
        contribution = float(contrib[idx])
        raw = row.get(feature)
        if raw is None or (isinstance(raw, float) and np.isnan(raw)):
            value: Any = "—"
        elif isinstance(raw, (np.integer,)):
            value = int(raw)
        elif isinstance(raw, (np.floating,)):
            value = float(raw)
        else:  # categorical: Arabic display value
            value = category_value_label_ar(feature, raw)
        drivers.append(
            {
                "feature": feature,
                "label_ar": FEATURE_LABELS_AR.get(feature, feature),
                "value": value,
                "direction": "يرفع الخطورة" if contribution >= 0 else "يخفض الخطورة",
                "magnitude": _round(abs(contribution) / max_abs) if max_abs > 0 else 0.0,
                "contribution": _round(contribution),
            }
        )

    return {
        "student_id": str(row["student_id"]),
        "risk_probability": float(row["risk_probability"]),
        "risk_level": str(row["risk_level"]),
        "risk_level_ar": risk_label_ar(row["risk_level"]),
        "horizon": horizon,
        "method_ar": (
            f"{attrib['method_label']} — {attrib['unit_label']}. "
            "المساهمة موقّعة: الموجبة ترفع الخطورة والسالبة تخفضها، "
            "والحجم نسبي إلى أكبر مساهمة لهذا الطالب (0 إلى 1). "
            "تفسير لارتباطات النموذج لا إثبات سببية."
        ),
        "drivers": drivers,
    }


# --------------------------------------------------------------------------
# 3. Fairness audit
# --------------------------------------------------------------------------

def _provided_risk_probability(record: dict[str, Any]) -> float | None:
    """Risk probability already carried by the record, if any."""
    for key in ("risk_probability", "احتمال_الخطورة"):
        value = record.get(key)
        if value is not None and str(value).strip() != "":
            try:
                prob = float(value)
            except (TypeError, ValueError):
                continue
            if prob > 1:  # percent stored in the probability field
                prob = prob / 100.0
            if 0.0 <= prob <= 1.0:
                return prob
    for key in ("risk_percent", "نسبة_الخطورة"):
        value = record.get(key)
        if value is not None and str(value).strip() != "":
            try:
                percent = float(value)
            except (TypeError, ValueError):
                continue
            if 0.0 <= percent <= 100.0:
                return percent / 100.0
    level = record.get("risk_level") or record.get("مستوى_الخطورة")
    if level:
        normalized = normalize_risk_level(level)
        if normalized == "High":
            return 1.0
        if normalized in ("Medium", "Low"):
            return 0.0
    return None


def _score_records(records: list[dict[str, Any]]) -> list[float]:
    """Early-horizon risk probability per record: provided risk fields win,
    otherwise the serving engine scores the record (defaults fill gaps)."""
    probs: list[float | None] = [_provided_risk_probability(r) for r in records]
    missing = [i for i, p in enumerate(probs) if p is None]
    if missing:
        model, active_info, _ = get_model_and_info("early")
        norm_df = normalize_batch_payload([records[i] for i in missing], horizon="early")
        scored = score_dataframe(norm_df, model, active_info["features_used"])
        for pos, i in enumerate(missing):
            probs[i] = float(scored.iloc[pos]["risk_probability"])
    return [float(p or 0.0) for p in probs]


def _attribute_value(record: dict[str, Any], attribute: str) -> str:
    """Demographic value as provided (Arabic normalized to machine form).
    Missing stays missing — defaults must not invent a demographic group."""
    raw = record.get(attribute)
    if raw is None or str(raw).strip() == "":
        return ""
    text = str(raw).strip()
    return normalize_category_value(attribute, text) or text


def fairness_audit(students: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if students:
        records = [canonicalize_record_keys(dict(s)) for s in students]
        source_ar = "دفعة الطلاب الحالية المُرسلة في الطلب"
    else:
        records = load_default_data().to_dict(orient="records")
        source_ar = (
            "العينة المرجعية UCI (بيانات مرجعية ليست بيانات مدرسة فعلية)"
        )
    probs = _score_records(records)
    high = [p >= RISK_HIGH_CUTOFF for p in probs]

    groups: list[dict[str, Any]] = []
    for attribute in FAIRNESS_ATTRIBUTES:
        buckets: dict[str, list[int]] = {}
        for i, record in enumerate(records):
            buckets.setdefault(_attribute_value(record, attribute), []).append(i)
        categories: list[dict[str, Any]] = []
        for value in sorted(buckets, key=lambda v: (v == "", v)):
            idxs = buckets[value]
            high_count = sum(1 for i in idxs if high[i])
            categories.append(
                {
                    "value": value if value else "unknown",
                    "label_ar": (
                        category_value_label_ar(attribute, value)
                        if value
                        else "غير معروف"
                    ),
                    "n": len(idxs),
                    "high_risk_count": int(high_count),
                    "high_risk_rate": _round(high_count / len(idxs)) if idxs else 0.0,
                }
            )
        rates = [c["high_risk_rate"] for c in categories]
        small_n = any(c["n"] < FAIRNESS_SMALL_N for c in categories)
        if rates and max(rates) > 0 and min(rates) == 0:
            disparity: float | None = None  # undefined (division by zero)
        elif rates and min(rates) > 0:
            disparity = _round(max(rates) / min(rates), 3)
        else:
            disparity = 1.0

        flags: list[str] = []
        if disparity is None:
            top = max(categories, key=lambda c: c["high_risk_rate"])
            flags.append(
                f"تنبيه عدالة: توجد فئات بلا أي طالب خطورة عالية بينما فئة "
                f"«{top['label_ar']}» عند {top['high_risk_rate']:.1%}؛ "
                "نسبة التفاوت غير معرّفة وتستحق المراجعة."
            )
        elif disparity > FAIRNESS_DISPARITY_FLAG:
            top = max(categories, key=lambda c: c["high_risk_rate"])
            bottom = min(categories, key=lambda c: c["high_risk_rate"])
            flags.append(
                f"تنبيه عدالة: معدل الخطورة العالية في فئة «{top['label_ar']}» "
                f"({top['high_risk_rate']:.1%}) أعلى بمقدار {disparity:.2f} مرة "
                f"من فئة «{bottom['label_ar']}» ({bottom['high_risk_rate']:.1%})؛ "
                "راجع الأسباب قبل أي قرار — الفرق ارتباط لا إثبات تمييز."
            )
        if small_n:
            flags.append(
                "تنبيه: إحدى الفئات صغيرة العدد (أقل من 30 طالبًا)؛ "
                "نسبتها غير مستقرة ولا تُبنى عليها استنتاجات."
            )
        groups.append(
            {
                "attribute": attribute,
                "label_ar": FEATURE_LABELS_AR.get(attribute, attribute),
                "categories": categories,
                "disparity_ratio": disparity,
                "flag_ar": " ".join(flags) if flags else None,
                "small_n": small_n,
            }
        )

    return {
        "source_ar": source_ar,
        "n": len(records),
        "horizon": "early",
        "high_risk_threshold": RISK_HIGH_CUTOFF,
        "method_ar": (
            "الخطورة العالية = احتمال خطورة 0.65 فأكثر بنموذج التنبؤ المبكر "
            "(أو قيمة الخطورة المرفقة بالسجل إن وُجدت). نسبة التفاوت = أعلى "
            "معدل خطورة عالية بين الفئات مقسومًا على أدناه."
        ),
        "groups": groups,
    }


# --------------------------------------------------------------------------
# 4. Intervention impact between two monthly snapshots
# --------------------------------------------------------------------------

def _section_risk(section: dict[str, Any]) -> float | None:
    for key in ("risk", "risk_probability"):
        value = section.get(key)
        if value is not None and str(value).strip() != "":
            try:
                prob = float(value)
            except (TypeError, ValueError):
                continue
            if prob > 1:
                prob = prob / 100.0
            if 0.0 <= prob <= 1.0:
                return prob
    value = section.get("risk_percent")
    if value is not None and str(value).strip() != "":
        try:
            percent = float(value)
        except (TypeError, ValueError):
            return None
        if 0.0 <= percent <= 100.0:
            return percent / 100.0
    return None


def _section_month(section: dict[str, Any]) -> str:
    match = re.search(r"(\d{4})-(0[1-9]|1[0-2])", str(section.get("month") or ""))
    return f"{match.group(1)}-{match.group(2)}" if match else ""


def intervention_impact(
    sections: list[dict[str, Any]],
    month_a: str | None = None,
    month_b: str | None = None,
) -> dict[str, Any]:
    """Compare the same students' stored monthly risk between two months.

    ``sections`` rows carry student_id / month / risk(_percent) and,
    when the webhook joins them, plan_status (current plan status) and
    class_name. Improved = delta <= -0.05, worsened = delta >= +0.05.
    """
    by_student_month: dict[tuple[str, str], dict[str, Any]] = {}
    months: set[str] = set()
    for section in sections:
        sid = str(section.get("student_id") or "").strip()
        month = _section_month(section)
        risk = _section_risk(section)
        if not sid or not month or risk is None:
            continue
        months.add(month)
        by_student_month[(sid, month)] = {**section, "_risk": risk, "_month": month}

    available = sorted(months)
    if not month_a and len(available) >= 2:
        month_a = available[-2]
    if not month_b and len(available) >= 2:
        month_b = available[-1]
    month_a = month_a or (available[0] if available else "")
    month_b = month_b or (available[-1] if available else "")

    empty_summary = {
        "improved": 0,
        "stable": 0,
        "worsened": 0,
        "total": 0,
        "avg_risk_delta": 0.0,
    }
    base = {
        "month_a": month_a or None,
        "month_b": month_b or None,
        "available_months": available,
    }
    if len(available) < 2 or month_a not in months or month_b not in months \
            or month_a == month_b:
        return {
            **base,
            "summary": empty_summary,
            "by_plan_status": [],
            "top_improvers": [],
            "note_ar": (
                "لا توجد لقطتان شهريتان قابلتان للمقارنة بعد؛ يُبنى هذا "
                "المؤشر تلقائيًا مع تراكم أقسام التقارير الشهرية (قسم لكل "
                "طالب كل شهر)، وسيظهر أثر التدخلات عند توفر شهرين على الأقل."
            ),
        }

    paired: list[dict[str, Any]] = []
    student_ids = {sid for sid, _ in by_student_month}
    for sid in sorted(student_ids):
        a = by_student_month.get((sid, month_a))
        b = by_student_month.get((sid, month_b))
        if not a or not b:
            continue
        plan_status = normalize_plan_status(
            b.get("plan_status") or a.get("plan_status") or ""
        )
        paired.append(
            {
                "student_id": sid,
                "risk_a": a["_risk"],
                "risk_b": b["_risk"],
                "delta": b["_risk"] - a["_risk"],
                "status_ar": plan_status or "غير محددة",
            }
        )

    if not paired:
        return {
            **base,
            "summary": empty_summary,
            "by_plan_status": [],
            "top_improvers": [],
            "note_ar": (
                "لا يوجد طلاب لديهم قسما تقرير في الشهرين المختارين معًا؛ "
                "اختر شهرين آخرين أو انتظر تراكم التقارير الشهرية."
            ),
        }

    improved = sum(1 for p in paired if p["delta"] <= -IMPACT_DELTA_THRESHOLD)
    worsened = sum(1 for p in paired if p["delta"] >= IMPACT_DELTA_THRESHOLD)
    summary = {
        "improved": improved,
        "stable": len(paired) - improved - worsened,
        "worsened": worsened,
        "total": len(paired),
        "avg_risk_delta": _round(float(np.mean([p["delta"] for p in paired]))),
    }

    by_status: dict[str, list[float]] = {}
    for p in paired:
        by_status.setdefault(p["status_ar"], []).append(p["delta"])
    by_plan_status = [
        {
            "status_ar": status,
            "count": len(deltas),
            "avg_risk_delta": _round(float(np.mean(deltas))),
        }
        for status, deltas in sorted(by_status.items())
    ]

    top_improvers = [
        {
            "student_id": p["student_id"],
            "risk_a": _round(p["risk_a"]),
            "risk_b": _round(p["risk_b"]),
            "delta": _round(p["delta"]),
        }
        for p in sorted(paired, key=lambda p: p["delta"])[:10]
        if p["delta"] < 0
    ]

    return {
        **base,
        "summary": summary,
        "by_plan_status": by_plan_status,
        "top_improvers": top_improvers,
        "note_ar": (
            "التحسّن = انخفاض احتمال الخطورة 0.05 فأكثر بين الشهرين، "
            "والتدهور = ارتفاعه 0.05 فأكثر. حالة الخطة هي الحالة الحالية "
            "المسجلة في خطط_التحسين لا لقطة تاريخية، والحركة ارتباط لا "
            "إثبات أن التدخل سببها."
        ),
    }


# --------------------------------------------------------------------------
# 7. Anonymized research export (whitelist only)
# --------------------------------------------------------------------------

# Whitelist: model features + risk outputs + month/plan context + outcome.
# Names, photos, emails, contacts and class are NEVER exported.
_EXPORT_EXTRA_COLUMNS = (
    "risk_probability",
    "risk_percent",
    "risk_level",
    "horizon",
    "month",
    "plan_status",
    "at_risk",
)
_EXPORT_EXTRA_META: dict[str, dict[str, str]] = {
    "student_id": {
        "label_ar": "معرّف الطالب البحثي",
        "type": "text",
        "description_ar": "معرّف مجهول؛ عند التعمية بصمة SHA-256 مختصرة ببادئة بحث- لا يمكن عكسها لمعرفة الطالب.",
        "allowed_values": "",
    },
    "risk_probability": {
        "label_ar": "احتمال الخطورة",
        "type": "numeric",
        "description_ar": "احتمال الخطورة التقديري من النموذج بين 0 و1.",
        "allowed_values": "0 – 1",
    },
    "risk_percent": {
        "label_ar": "نسبة الخطورة",
        "type": "numeric",
        "description_ar": "احتمال الخطورة كنسبة مئوية بين 0 و100.",
        "allowed_values": "0 – 100",
    },
    "risk_level": {
        "label_ar": "مستوى الخطورة",
        "type": "categorical",
        "description_ar": "تصنيف الخطورة عند عتبتي 0.35 و0.65.",
        "allowed_values": "Low = منخفضة؛ Medium = متوسطة؛ High = عالية",
    },
    "horizon": {
        "label_ar": "نوع التنبؤ",
        "type": "categorical",
        "description_ar": "مبكر (دون درجة الفترة الثانية) أو متأخر (بها).",
        "allowed_values": "early = مبكر؛ late = متأخر",
    },
    "month": {
        "label_ar": "الشهر",
        "type": "text",
        "description_ar": "شهر اللقطة بصيغة سنة-شهر.",
        "allowed_values": "YYYY-MM",
    },
    "plan_status": {
        "label_ar": "حالة خطة التحسين",
        "type": "categorical",
        "description_ar": "حالة خطة التحسين الحالية المسجلة للطالب.",
        "allowed_values": "لم تبدأ؛ قيد التنفيذ؛ تحتاج مراجعة؛ مكتملة؛ متعثرة",
    },
    "at_risk": {
        "label_ar": "معرّض للتعثر (النتيجة)",
        "type": "categorical",
        "description_ar": "1 إذا كانت الدرجة النهائية G3 أقل من 10 من 20 في البيانات المرجعية، وإلا 0.",
        "allowed_values": "0؛ 1",
    },
}


def _pseudonym(student_id: str, fallback_seed: str) -> str:
    digest = hashlib.sha256((student_id or fallback_seed).encode("utf-8")).hexdigest()
    return f"بحث-{digest[:12]}"


def _export_value(column: str, value: Any) -> Any:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ""
    if column in FEATURE_METADATA and FEATURE_METADATA[column]["kind"] == "categorical":
        text = str(value).strip()
        return normalize_category_value(column, text) or text
    if column == "risk_level":
        return normalize_risk_level(value)
    if column == "horizon":
        return normalize_horizon(value, default=str(value))
    if column == "plan_status":
        return normalize_plan_status(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    return value


def _dictionary_row(column: str) -> dict[str, str]:
    if column in _EXPORT_EXTRA_META:
        meta = _EXPORT_EXTRA_META[column]
        return {"column": column, **meta}
    feature = FEATURE_METADATA[column]
    allowed = feature.get("allowed_values") or []
    if allowed:
        allowed_text = "؛ ".join(
            f"{v} = {category_value_label_ar(column, v)}" for v in allowed
        )
    elif feature["kind"] == "numeric":
        allowed_text = f"{feature.get('min')} – {feature.get('max')}"
    else:
        allowed_text = ""
    return {
        "column": column,
        "label_ar": FEATURE_LABELS_AR.get(column, column),
        "type": feature["kind"],
        "description_ar": feature.get("help_ar") or FEATURE_LABELS_AR.get(column, column),
        "allowed_values": allowed_text,
    }


def _to_csv(rows: list[dict[str, Any]], columns: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: row.get(c, "") for c in columns})
    # BOM so Excel opens the Arabic dictionary correctly.
    return "\ufeff" + buffer.getvalue()


def research_export(
    students: list[dict[str, Any]], pseudonymize: bool = True
) -> dict[str, Any]:
    records = [canonicalize_record_keys(dict(s)) for s in students]
    present: set[str] = set()
    for record in records:
        present.update(record.keys())

    columns = ["student_id"]
    columns += [c for c in FEATURE_METADATA if c in present]
    columns += [c for c in _EXPORT_EXTRA_COLUMNS if c in present]

    rows: list[dict[str, Any]] = []
    for i, record in enumerate(records):
        raw_id = str(record.get("student_id") or "").strip()
        if pseudonymize:
            export_id = _pseudonym(
                raw_id,
                json.dumps(record, ensure_ascii=False, sort_keys=True, default=str),
            )
        else:
            export_id = raw_id or f"بحث-{i + 1:04d}"
        row = {"student_id": export_id}
        for column in columns[1:]:
            row[column] = _export_value(column, record.get(column))
        rows.append(row)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dictionary_columns = ["column", "label_ar", "type", "description_ar", "allowed_values"]
    dictionary_rows = [_dictionary_row(c) for c in columns]
    return {
        "filename": f"sanad-research-export-{stamp}.csv",
        "csv": _to_csv(rows, columns),
        "dictionary_filename": f"sanad-research-dictionary-{stamp}.csv",
        "dictionary_csv": _to_csv(dictionary_rows, dictionary_columns),
        "rows": len(rows),
        "columns": columns,
        "column_count": len(columns),
        "pseudonymized": bool(pseudonymize),
        "note_ar": (
            "تصدير بحثي مجهول: بلا أسماء أو صور أو بريد أو جهات اتصال أو فصل؛ "
            "الأعمدة قائمة بيضاء من متغيرات النموذج ومخرجات الخطورة فقط، "
            "والقيم الفئوية بصيغتها الآلية مع شرحها في قاموس البيانات."
        ),
    }
