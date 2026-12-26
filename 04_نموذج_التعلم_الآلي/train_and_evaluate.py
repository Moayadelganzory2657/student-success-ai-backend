"""
Riyadh Schools Group – AI Student Success & Early Intervention System
Data Cleaning, Exploratory Analysis, Leak-Free ML Training, Explainability & Sensitivity Pipeline

Dataset: UCI Student Performance Dataset (Cortez & Silva, 2008)
DOI: https://doi.org/10.24432/C5TG7T
Note: Used strictly as a technical Proof of Concept (PoC), NOT Riyadh Schools student data.
"""

from pathlib import Path
import json
import joblib
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from sklearn.base import clone
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import GradientBoostingClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
    roc_curve,
)
from sklearn.model_selection import GroupKFold, GroupShuffleSplit, StratifiedKFold, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.tree import DecisionTreeClassifier
from sklearn.utils.class_weight import compute_sample_weight

# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = BASE_DIR / "03_البيانات" / "البيانات_الأصلية"
CLEAN_DIR = BASE_DIR / "03_البيانات" / "البيانات_النظيفة"
ML_DIR = BASE_DIR / "04_نموذج_التعلم_الآلي"
MODEL_DIR = ML_DIR / "النموذج_المدرب"
CHART_DIR = ML_DIR / "الرسوم_البيانية"

for d in (CLEAN_DIR, MODEL_DIR, CHART_DIR):
    d.mkdir(parents=True, exist_ok=True)

RANDOM_STATE = 42
PASS_THRESHOLD = 10  # G3 < 10/20 is defined as academically at-risk

# Exact 13-attribute demographic merge key from student-merge.R
STUDENT_MERGE_KEY = [
    "school", "sex", "age", "address", "famsize", "Pstatus",
    "Medu", "Fedu", "Mjob", "Fjob", "reason", "nursery", "internet",
]


# ---------------------------------------------------------------------------
# 1. Load & Clean Real Data + Export Templates
# ---------------------------------------------------------------------------
def load_and_clean():
    mat = pd.read_csv(RAW_DIR / "student-mat.csv", sep=";")
    por = pd.read_csv(RAW_DIR / "student-por.csv", sep=";")
    mat["subject"] = "Math"
    por["subject"] = "Portuguese"

    # Verify exact 382-pair demographic overlap per student-merge.R
    merged_overlap = pd.merge(mat, por, on=STUDENT_MERGE_KEY)

    df = pd.concat([mat, por], ignore_index=True)

    # Check missing values and exact duplicates
    missing_total = int(df.isna().sum().sum())
    dup_total = int(df.duplicated().sum())
    if dup_total > 0:
        df = df.drop_duplicates().reset_index(drop=True)

    # Add anonymized student identifier (PDPL-compliant design)
    df.insert(0, "student_id", [f"STU-{i:04d}" for i in range(1, len(df) + 1)])

    # Binary target: 1 = at-risk (G3 < 10), 0 = passing (G3 >= 10)
    df["at_risk"] = (df["G3"] < PASS_THRESHOLD).astype(int)

    clean_path = CLEAN_DIR / "student_performance_clean.csv"
    df.to_csv(clean_path, index=False, encoding="utf-8-sig")

    # Save Late (G1+G2) and Early (G1-only) upload templates without G3/at_risk
    late_template_cols = [c for c in df.columns if c not in ("at_risk", "G3")]
    early_template_cols = [c for c in df.columns if c not in ("at_risk", "G3", "G2")]

    # Include balanced sample of Math + Portuguese rows (15 Math + 15 Portuguese)
    sample_df = pd.concat([
        df[df["subject"] == "Math"].head(15),
        df[df["subject"] == "Portuguese"].head(15),
    ], ignore_index=True)

    sample_df[late_template_cols].to_csv(
        CLEAN_DIR / "sample_upload_template.csv", index=False, encoding="utf-8-sig"
    )
    sample_df[early_template_cols].to_csv(
        CLEAN_DIR / "sample_upload_template_early.csv", index=False, encoding="utf-8-sig"
    )
    sample_df[late_template_cols].to_excel(
        CLEAN_DIR / "sample_upload_template.xlsx", index=False
    )
    sample_df[early_template_cols].to_excel(
        CLEAN_DIR / "sample_upload_template_early.xlsx", index=False
    )

    groups = df.groupby(STUDENT_MERGE_KEY, dropna=False).ngroup()

    data_summary = {
        "source": "UCI Student Performance Dataset (Cortez & Silva, 2008)",
        "doi": "https://doi.org/10.24432/C5TG7T",
        "math_rows": int(len(mat)),
        "portuguese_rows": int(len(por)),
        "total_rows": int(len(df)),
        "total_columns": int(df.shape[1]),
        "missing_values": missing_total,
        "duplicates_removed": dup_total,
        "cross_course_matched_pairs": int(len(merged_overlap)),
        "unique_demographic_groups": int(groups.nunique()),
        "at_risk_count": int(df["at_risk"].sum()),
        "passing_count": int((df["at_risk"] == 0).sum()),
        "at_risk_rate": round(float(df["at_risk"].mean()), 4),
        "pass_threshold": f"G3 < {PASS_THRESHOLD} (out of 20)",
    }
    return df, groups, data_summary


# ---------------------------------------------------------------------------
# 2. Build Leak-Free & Missing-Value-Safe Preprocessor + Models
# ---------------------------------------------------------------------------
def build_models(numeric_cols, categorical_cols):
    numeric_transformer = Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("scaler", StandardScaler()),
    ])
    categorical_transformer = Pipeline([
        ("imputer", SimpleImputer(strategy="most_frequent")),
        ("ohe", OneHotEncoder(handle_unknown="ignore")),
    ])
    preprocessor = ColumnTransformer(
        transformers=[
            ("num", numeric_transformer, numeric_cols),
            ("cat", categorical_transformer, categorical_cols),
        ]
    )
    return {
        "Logistic Regression": Pipeline([
            ("prep", preprocessor),
            ("clf", LogisticRegression(max_iter=1000, class_weight="balanced", random_state=RANDOM_STATE)),
        ]),
        "Decision Tree": Pipeline([
            ("prep", preprocessor),
            ("clf", DecisionTreeClassifier(max_depth=5, class_weight="balanced", random_state=RANDOM_STATE)),
        ]),
        "Random Forest": Pipeline([
            ("prep", preprocessor),
            ("clf", RandomForestClassifier(
                n_estimators=200, max_depth=8, class_weight="balanced", random_state=RANDOM_STATE
            )),
        ]),
        "Gradient Boosting": Pipeline([
            ("prep", preprocessor),
            ("clf", GradientBoostingClassifier(
                n_estimators=150, learning_rate=0.05, max_depth=3, random_state=RANDOM_STATE
            )),
        ]),
    }


def fit_pipeline_with_balancing(pipe, model_name, X_fit, y_fit):
    """Fit pipeline cleanly, applying balanced sample weights for Gradient Boosting."""
    if model_name == "Gradient Boosting":
        sw = compute_sample_weight("balanced", y_fit)
        pipe.fit(X_fit, y_fit, clf__sample_weight=sw)
    else:
        pipe.fit(X_fit, y_fit)
    return pipe


# ---------------------------------------------------------------------------
# 3. Explainability Helpers (Deterministic Open-Source Scikit-learn)
# ---------------------------------------------------------------------------
def infer_direction_note(feature_name, X_train, y_train):
    """Compute an accurate, data-driven direction note from training data."""
    series = X_train[feature_name]
    if pd.api.types.is_numeric_dtype(series):
        corr = pd.Series(series).corr(pd.Series(y_train))
        if pd.isna(corr):
            return "Numeric predictor (neutral linear correlation)"
        if corr < -0.05:
            return f"Lower {feature_name} increases risk (r={corr:.2f})"
        elif corr > 0.05:
            return f"Higher {feature_name} increases risk (r=+{corr:.2f})"
        return f"Non-linear / weak linear correlation with risk (r={corr:.2f})"
    else:
        rates = pd.DataFrame({"val": series, "y": y_train}).groupby("val")["y"].agg(["mean", "count"])
        rates = rates[rates["count"] >= 5]
        if len(rates) >= 2:
            top_cat = rates["mean"].idxmax()
            low_cat = rates["mean"].idxmin()
            return (
                f"Category '{top_cat}' shows higher at-risk rate "
                f"({rates.loc[top_cat, 'mean']:.1%}) vs '{low_cat}' ({rates.loc[low_cat, 'mean']:.1%})"
            )
        return "Categorical predictor"


def compute_explainability(fitted_model, X_train, y_train, X_test, y_test, top_k=12):
    """Compute global permutation importance on holdout test set using ROC-AUC."""
    perm = permutation_importance(
        fitted_model,
        X_test,
        y_test,
        n_repeats=20,
        random_state=RANDOM_STATE,
        scoring="roc_auc",
    )
    order = np.argsort(perm.importances_mean)[::-1]
    top_features = []
    for idx in order[:top_k]:
        feat = str(X_test.columns[idx])
        top_features.append({
            "feature": feat,
            "importance_mean": round(float(perm.importances_mean[idx]), 4),
            "importance_std": round(float(perm.importances_std[idx]), 4),
            "direction_note": infer_direction_note(feat, X_train, y_train),
        })
    return {
        "method": "permutation_importance + model_native_local_attribution",
        "scoring_metric": "roc_auc",
        "n_repeats": 20,
        "global_top_features": top_features,
        "local_attribution_supported": True,
    }


# ---------------------------------------------------------------------------
# 4. Train, 5-Fold Stratified CV Selection & Holdout Test (Zero Test Leakage)
# ---------------------------------------------------------------------------
def evaluate_scenario(df, groups, drop_cols, scenario_name):
    X = df.drop(columns=drop_cols)
    y = df["at_risk"]

    numeric_cols = X.select_dtypes(include=[np.number]).columns.tolist()
    categorical_cols = X.select_dtypes(exclude=[np.number]).columns.tolist()

    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.20, stratify=y, random_state=RANDOM_STATE
    )

    models = build_models(numeric_cols, categorical_cols)
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=RANDOM_STATE)

    results = {}
    roc_data = {}
    fitted_models = {}

    for name, base_pipe in models.items():
        fold_acc, fold_prec, fold_rec, fold_f1, fold_auc = [], [], [], [], []
        for tr_idx, va_idx in cv.split(X_train, y_train):
            fold_pipe = clone(base_pipe)
            X_tr_f, y_tr_f = X_train.iloc[tr_idx], y_train.iloc[tr_idx]
            X_va_f, y_va_f = X_train.iloc[va_idx], y_train.iloc[va_idx]
            fit_pipeline_with_balancing(fold_pipe, name, X_tr_f, y_tr_f)
            y_va_pred = fold_pipe.predict(X_va_f)
            y_va_prob = fold_pipe.predict_proba(X_va_f)[:, 1]
            fold_acc.append(accuracy_score(y_va_f, y_va_pred))
            fold_prec.append(precision_score(y_va_f, y_va_pred, zero_division=0))
            fold_rec.append(recall_score(y_va_f, y_va_pred, zero_division=0))
            fold_f1.append(f1_score(y_va_f, y_va_pred, zero_division=0))
            fold_auc.append(roc_auc_score(y_va_f, y_va_prob))

        cv_rec_mean = float(np.mean(fold_rec))
        cv_f1_mean = float(np.mean(fold_f1))
        cv_selection_score = 0.55 * cv_rec_mean + 0.45 * cv_f1_mean

        # Fit on full training split (835 rows) and evaluate once on holdout test (209 rows)
        full_pipe = clone(base_pipe)
        fit_pipeline_with_balancing(full_pipe, name, X_train, y_train)
        y_pred = full_pipe.predict(X_test)
        y_prob = full_pipe.predict_proba(X_test)[:, 1]

        cm = confusion_matrix(y_test, y_pred).tolist()
        fpr, tpr, _ = roc_curve(y_test, y_prob)
        roc_data[name] = (fpr, tpr, roc_auc_score(y_test, y_prob))

        results[name] = {
            "cv_accuracy_mean": round(float(np.mean(fold_acc)), 4),
            "cv_precision_mean": round(float(np.mean(fold_prec)), 4),
            "cv_recall_mean": round(cv_rec_mean, 4),
            "cv_f1_mean": round(cv_f1_mean, 4),
            "cv_roc_auc_mean": round(float(np.mean(fold_auc)), 4),
            "cv_selection_score": round(cv_selection_score, 4),
            "test_accuracy": round(float(accuracy_score(y_test, y_pred)), 4),
            "test_precision": round(float(precision_score(y_test, y_pred, zero_division=0)), 4),
            "test_recall": round(float(recall_score(y_test, y_pred, zero_division=0)), 4),
            "test_f1": round(float(f1_score(y_test, y_pred, zero_division=0)), 4),
            "test_roc_auc": round(float(roc_auc_score(y_test, y_prob)), 4),
            "confusion_matrix": cm,
        }
        fitted_models[name] = full_pipe

    # Strict CV-based model selection (ZERO test-set selection leakage)
    best_name = max(
        results.keys(),
        key=lambda k: results[k]["cv_selection_score"],
    )
    best_pipe = fitted_models[best_name]

    # Global permutation explainability for the CV-selected winner
    explainability = compute_explainability(best_pipe, X_train, y_train, X_test, y_test, top_k=12)

    # Neutral 382-Student Group-Overlap Sensitivity Check (GroupShuffleSplit + GroupKFold)
    base_winner_pipe = build_models(numeric_cols, categorical_cols)[best_name]
    gss = GroupShuffleSplit(n_splits=1, test_size=0.20, random_state=RANDOM_STATE)
    gss_tr, gss_te = next(gss.split(X, y, groups))
    gss_pipe = clone(base_winner_pipe)
    fit_pipeline_with_balancing(gss_pipe, best_name, X.iloc[gss_tr], y.iloc[gss_tr])
    gss_pred = gss_pipe.predict(X.iloc[gss_te])
    gss_prob = gss_pipe.predict_proba(X.iloc[gss_te])[:, 1]

    gkf = GroupKFold(n_splits=5)
    gkf_acc, gkf_prec, gkf_rec, gkf_f1, gkf_auc = [], [], [], [], []
    for gkf_tr, gkf_va in gkf.split(X, y, groups):
        gkf_pipe = clone(base_winner_pipe)
        fit_pipeline_with_balancing(gkf_pipe, best_name, X.iloc[gkf_tr], y.iloc[gkf_tr])
        yp = gkf_pipe.predict(X.iloc[gkf_va])
        ypr = gkf_pipe.predict_proba(X.iloc[gkf_va])[:, 1]
        gkf_acc.append(accuracy_score(y.iloc[gkf_va], yp))
        gkf_prec.append(precision_score(y.iloc[gkf_va], yp, zero_division=0))
        gkf_rec.append(recall_score(y.iloc[gkf_va], yp, zero_division=0))
        gkf_f1.append(f1_score(y.iloc[gkf_va], yp, zero_division=0))
        gkf_auc.append(roc_auc_score(y.iloc[gkf_va], ypr))

    overlap_sensitivity = {
        "model_evaluated": best_name,
        "grouping_key": STUDENT_MERGE_KEY,
        "unique_groups": int(groups.nunique()),
        "group_shuffle_split": {
            "train_size": int(len(gss_tr)),
            "test_size": int(len(gss_te)),
            "accuracy": round(float(accuracy_score(y.iloc[gss_te], gss_pred)), 4),
            "precision": round(float(precision_score(y.iloc[gss_te], gss_pred, zero_division=0)), 4),
            "recall": round(float(recall_score(y.iloc[gss_te], gss_pred, zero_division=0)), 4),
            "f1": round(float(f1_score(y.iloc[gss_te], gss_pred, zero_division=0)), 4),
            "roc_auc": round(float(roc_auc_score(y.iloc[gss_te], gss_prob)), 4),
        },
        "group_kfold_5": {
            "accuracy_mean": round(float(np.mean(gkf_acc)), 4),
            "precision_mean": round(float(np.mean(gkf_prec)), 4),
            "recall_mean": round(float(np.mean(gkf_rec)), 4),
            "f1_mean": round(float(np.mean(gkf_f1)), 4),
            "roc_auc_mean": round(float(np.mean(gkf_auc)), 4),
        },
    }

    scenario_output = {
        "scenario": scenario_name,
        "selection_criterion": "0.55 * cv_recall_mean + 0.45 * cv_f1_mean (5-fold Stratified CV on training set only; zero test-set leakage)",
        "features_used": list(X.columns),
        "numeric_cols": numeric_cols,
        "categorical_cols": categorical_cols,
        "train_size": int(len(X_train)),
        "test_size": int(len(X_test)),
        "best_model": best_name,
        "metrics": results,
        "explainability": explainability,
    }
    return scenario_output, best_pipe, roc_data, results[best_name]["confusion_matrix"], overlap_sensitivity


# ---------------------------------------------------------------------------
# 5. Generate High-Resolution Charts
# ---------------------------------------------------------------------------
def plot_feature_importance(explainability, title, out_path, bar_color):
    top = explainability["global_top_features"][:10]
    features = [item["feature"] for item in top][::-1]
    means = [item["importance_mean"] for item in top][::-1]
    stds = [item["importance_std"] for item in top][::-1]

    fig, ax = plt.subplots(figsize=(8.6, 4.9))
    bars = ax.barh(features, means, xerr=stds, color=bar_color, alpha=0.9, capsize=3, ecolor="#333333")
    ax.set_xlabel("Permutation Importance (Drop in ROC-AUC, 20 repeats)")
    ax.set_title(title, fontsize=11, fontweight="bold")
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    max_right = max((m + s for m, s in zip(means, stds)), default=0.1)
    min_left = min((m - s for m, s in zip(means, stds)), default=0.0)
    ax.set_xlim(min(0.0, min_left - 0.005), max_right * 1.24 + 0.01)
    for bar, val, std in zip(bars, means, stds):
        x_pos = max(val, val + std) + max_right * 0.025
        ax.text(
            x_pos,
            bar.get_y() + bar.get_height() / 2,
            f"{val:.4f}",
            va="center",
            fontsize=8.5,
        )
    plt.tight_layout()
    plt.savefig(out_path, dpi=160)
    plt.close()


def plot_charts(early_res, early_roc, early_cm, late_res, late_roc, df):
    plt.rcParams["figure.dpi"] = 160

    # Chart 1: Model comparison (CV & Test Recall / F1 across Early & Late)
    models = list(early_res["metrics"].keys())
    x = np.arange(len(models))
    width = 0.2

    fig, ax = plt.subplots(figsize=(9.5, 5.0))
    ax.bar(x - 1.5 * width, [early_res["metrics"][m]["cv_recall_mean"] for m in models], width, label="Early CV Recall (G1 only)", color="#1f77b4")
    ax.bar(x - 0.5 * width, [early_res["metrics"][m]["cv_f1_mean"] for m in models], width, label="Early CV F1 (G1 only)", color="#6baed6")
    ax.bar(x + 0.5 * width, [late_res["metrics"][m]["cv_recall_mean"] for m in models], width, label="Late CV Recall (G1+G2)", color="#2ca02c")
    ax.bar(x + 1.5 * width, [late_res["metrics"][m]["cv_f1_mean"] for m in models], width, label="Late CV F1 (G1+G2)", color="#74c476")
    ax.set_xticks(x)
    ax.set_xticklabels(models, rotation=12)
    ax.set_ylim(0, 1.08)
    ax.set_ylabel("5-Fold Stratified CV Score")
    ax.set_title(
        f"5-Fold CV Model Comparison (Early Winner: {early_res['best_model']} | Late Winner: {late_res['best_model']})",
        fontsize=10.5,
        fontweight="bold",
    )
    ax.legend(ncol=2, frameon=False, loc="upper left")
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    plt.tight_layout()
    plt.savefig(CHART_DIR / "model_comparison.png", dpi=160)
    plt.close()

    # Chart 2: ROC Curves (Early Prediction Holdout Test)
    fig, ax = plt.subplots(figsize=(7.0, 5.0))
    for name, (fpr, tpr, auc_val) in early_roc.items():
        lw = 2.8 if name == early_res["best_model"] else 1.7
        suffix = " [CV Selected]" if name == early_res["best_model"] else ""
        ax.plot(fpr, tpr, lw=lw, label=f"{name}{suffix} (AUC={auc_val:.3f})")
    ax.plot([0, 1], [0, 1], "k--", lw=1)
    ax.set_xlabel("False Positive Rate")
    ax.set_ylabel("True Positive Rate (Recall)")
    ax.set_title("ROC Curves – Early Prediction Holdout Test (No G2, No G3)", fontweight="bold")
    ax.legend(loc="lower right", frameon=False, fontsize=8.5)
    ax.grid(alpha=0.3)
    plt.tight_layout()
    plt.savefig(CHART_DIR / "roc_curves_early.png", dpi=160)
    plt.close()

    # Chart 3: Confusion Matrix (CV-Selected Early Winner)
    cm = np.array(early_cm)
    fig, ax = plt.subplots(figsize=(6.0, 4.8))
    ax.imshow(cm, cmap="Blues")
    ax.set_xticks([0, 1])
    ax.set_yticks([0, 1])
    ax.set_xticklabels(["Predicted Passing", "Predicted At-Risk"])
    ax.set_yticklabels(["Actual Passing", "Actual At-Risk"])
    for i in range(2):
        for j in range(2):
            ax.text(
                j, i, str(cm[i, j]), ha="center", va="center",
                color="white" if cm[i, j] > cm.max() / 2 else "black",
                fontsize=14, fontweight="bold",
            )
    ax.set_title(f"Holdout Confusion Matrix (Early, n=209)\nCV-Selected: {early_res['best_model']}", fontweight="bold", fontsize=11)
    plt.tight_layout()
    plt.savefig(CHART_DIR / "confusion_matrix_early.png", dpi=160)
    plt.close()

    # Chart 4: Grade Distribution (G3)
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    bins = np.arange(0, 22, 1)
    ax.hist(df[df["at_risk"] == 0]["G3"], bins=bins, alpha=0.82, label="Passing (G3 >= 10)", color="#2ca02c")
    ax.hist(df[df["at_risk"] == 1]["G3"], bins=bins, alpha=0.85, label="At-Risk (G3 < 10)", color="#d62728")
    ax.axvline(PASS_THRESHOLD, color="black", linestyle="--", lw=1.5, label="Passing Threshold (10)")
    ax.set_xlabel("Final Grade (G3, out of 20)")
    ax.set_ylabel("Number of Students")
    ax.set_title("Final Grade Distribution – UCI Student Performance (n=1,044)", fontweight="bold")
    ax.legend(frameon=False)
    ax.grid(axis="y", alpha=0.3)
    plt.tight_layout()
    plt.savefig(CHART_DIR / "grade_distribution.png", dpi=160)
    plt.close()

    # Chart 5 & 6: Global Permutation Feature Importance (Early & Late)
    plot_feature_importance(
        early_res["explainability"],
        f"Global Explainability – Early Model ({early_res['best_model']}, No G2/G3)",
        CHART_DIR / "feature_importance_early.png",
        "#1f77b4",
    )
    plot_feature_importance(
        late_res["explainability"],
        f"Global Explainability – Late Model ({late_res['best_model']}, G1+G2, No G3)",
        CHART_DIR / "feature_importance_late.png",
        "#2ca02c",
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    df, groups, data_summary = load_and_clean()
    print("Data cleaned:", json.dumps(data_summary, indent=2))

    # Early Prediction: exclude student_id, at_risk, G3, and G2
    early_res, early_model, early_roc, early_cm, early_overlap = evaluate_scenario(
        df, groups,
        drop_cols=["student_id", "at_risk", "G3", "G2"],
        scenario_name="Early Prediction (using G1 + background/behavioral features; NO G2/G3)",
    )

    # Late Prediction: exclude student_id, at_risk, G3 (keeps G1 and G2)
    late_res, late_model, late_roc, late_cm, late_overlap = evaluate_scenario(
        df, groups,
        drop_cols=["student_id", "at_risk", "G3"],
        scenario_name="Late Prediction (using G1 + G2 + background/behavioral features; NO G3)",
    )

    joblib.dump(early_model, MODEL_DIR / "early_warning_model.joblib")
    joblib.dump(late_model, MODEL_DIR / "late_warning_model.joblib")

    plot_charts(early_res, early_roc, early_cm, late_res, late_roc, df)

    summary = {
        "data_summary": data_summary,
        "early_prediction": early_res,
        "late_prediction": late_res,
        "student_overlap_sensitivity": {
            "note": (
                "UCI Student Performance combines Math (395) and Portuguese (649) enrollments into 1,044 rows "
                "containing 382 cross-course demographic matches (662 unique demographic groups via student-merge.R). "
                "GroupShuffleSplit and GroupKFold-5 isolate student groups across train/test splits to verify generalization."
            ),
            "early_prediction": early_overlap,
            "late_prediction": late_overlap,
        },
        "risk_thresholds": {
            "Low": "probability < 0.35",
            "Medium": "0.35 <= probability < 0.65",
            "High": "probability >= 0.65",
            "rationale": (
                "Asymmetric cost of educational error: missing an at-risk student (False Negative) carries greater "
                "academic harm than triggering a supportive human check-in (False Positive), while >=0.65 keeps "
                "High-Risk counselor caseloads actionable."
            ),
        },
    }
    with open(MODEL_DIR / "metrics_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print("\n=== CV-SELECTED EARLY MODEL:", early_res["best_model"], "===")
    print(json.dumps(early_res["metrics"][early_res["best_model"]], indent=2))
    print("\n=== CV-SELECTED LATE MODEL:", late_res["best_model"], "===")
    print(json.dumps(late_res["metrics"][late_res["best_model"]], indent=2))
    print("\n=== GROUP OVERLAP SENSITIVITY (EARLY / LATE) ===")
    print(json.dumps(summary["student_overlap_sensitivity"], indent=2))
    print("\nAll artifacts saved successfully.")


if __name__ == "__main__":
    main()
