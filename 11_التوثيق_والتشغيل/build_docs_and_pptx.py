"""
RETIRED LEGACY GENERATOR -> SAFE READ-ONLY VERIFICATION HELPER
-------------------------------------------------------------------------------
This script previously contained early M0 draft generators that overwrote
01_دراسة_مجموعة_مدارس_الرياض.docx, 02_الدراسات_السابقة.docx,
08_التقرير_الأكاديمي_المتكامل.docx, and Riyadh_Schools_AI_Strategy_MBA.pptx.

To protect the finalized M1–M5 deliverables from accidental clobbering, all
file-writing functions have been permanently retired. Running this script now
performs a safe, read-only integrity and reconciliation check across the project.
"""
import json
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
METRICS_PATH = BASE_DIR / "04_نموذج_التعلم_الآلي" / "النموذج_المدرب" / "metrics_summary.json"

REQUIRED_FILES = [
    BASE_DIR / "01_البحث_المؤسسي" / "01_دراسة_مجموعة_مدارس_الرياض.docx",
    BASE_DIR / "02_الدراسات_السابقة" / "02_الدراسات_السابقة.docx",
    BASE_DIR / "02_الدراسات_السابقة" / "03_قاعدة_بيانات_الأبحاث_والمصادر.xlsx",
    BASE_DIR / "03_البيانات" / "توثيق_المتغيرات_ومقارنة_البيانات.md",
    BASE_DIR / "04_نموذج_التعلم_الآلي" / "النموذج_المدرب" / "metrics_summary.json",
    BASE_DIR / "05_التطبيق" / "app.py",
    BASE_DIR / "06_الاستراتيجية" / "Riyadh_Schools_AI_Strategy_Report.docx",
    BASE_DIR / "07_الجدوى_المالية" / "نموذج_الجدوى_المالية.xlsx",
    BASE_DIR / "08_التقرير_الأكاديمي" / "التقرير_الأكاديمي_المتكامل.docx",
    BASE_DIR / "09_العرض_التقديمي" / "Riyadh_Schools_AI_Strategy_MBA.pptx",
    BASE_DIR / "10_مذكرة_المناقشة" / "مذكرة_المناقشة_وسيناريو_العرض.md",
    BASE_DIR / "11_التوثيق_والتشغيل" / "دليل_التشغيل.md",
    BASE_DIR / "11_التوثيق_والتشغيل" / "PROJECT_STATUS.md",
    BASE_DIR / "11_التوثيق_والتشغيل" / "requirements.txt",
]


def verify_read_only():
    print("[READ-ONLY AUDIT] Legacy DOCX/PPTX overwrite generator is retired.")
    missing = [str(p) for p in REQUIRED_FILES if not p.exists()]
    if missing:
        raise FileNotFoundError(f"Missing required deliverables: {missing}")

    for office_file in REQUIRED_FILES:
        if office_file.suffix in {".docx", ".pptx", ".xlsx"}:
            with zipfile.ZipFile(office_file, "r") as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise ValueError(f"Corrupt archive entry {bad} in {office_file}")

    with open(METRICS_PATH, "r", encoding="utf-8") as f:
        m = json.load(f)
    print(
        f"[OK] Early Winner: {m['early_prediction']['best_model']} "
        f"(CV Recall={m['early_prediction']['metrics'][m['early_prediction']['best_model']]['cv_recall_mean']:.4f})"
    )
    print(
        f"[OK] Late Winner:  {m['late_prediction']['best_model']} "
        f"(CV Recall={m['late_prediction']['metrics'][m['late_prediction']['best_model']]['cv_recall_mean']:.4f})"
    )
    print(f"[OK] All {len(REQUIRED_FILES)} core deliverables verified intact (read-only).")


if __name__ == "__main__":
    verify_read_only()
