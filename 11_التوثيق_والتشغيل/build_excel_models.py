"""
RETIRED LEGACY EXCEL GENERATOR -> SAFE READ-ONLY WORKBOOK AUDITOR
-------------------------------------------------------------------------------
This script previously overwrote 07_الجدوى_المالية/نموذج_الجدوى_المالية.xlsx
and 02_الدراسات_السابقة/03_قاعدة_بيانات_الأبحاث_والمصادر.xlsx with early
skeleton drafts.

All write operations have been permanently removed to safeguard M1 and M4
deliverables. Running this script performs a safe, read-only audit of both
Excel workbooks (sheet structure and formula error scan).
"""
from pathlib import Path
import openpyxl

BASE_DIR = Path(__file__).resolve().parent.parent
FIN_PATH = BASE_DIR / "07_الجدوى_المالية" / "نموذج_الجدوى_المالية.xlsx"
RES_PATH = BASE_DIR / "02_الدراسات_السابقة" / "03_قاعدة_بيانات_الأبحاث_والمصادر.xlsx"
EXCEL_ERRORS = ("#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#N/A", "#NUM!")


def audit_workbooks():
    print("[READ-ONLY AUDIT] Legacy Excel overwrite generator is retired.")
    for path in (FIN_PATH, RES_PATH):
        if not path.exists():
            raise FileNotFoundError(f"Workbook missing: {path}")
        wb_f = openpyxl.load_workbook(path, data_only=False)
        wb_v = openpyxl.load_workbook(path, data_only=True)
        err_count = 0
        for sname in wb_v.sheetnames:
            ws = wb_v[sname]
            for row in ws.iter_rows(values_only=True):
                for val in row:
                    if isinstance(val, str) and any(e in val for e in EXCEL_ERRORS):
                        err_count += 1
                        print(f"[ERROR] {path.name}!{sname}: {val}")
        print(f"[OK] {path.name}: sheets={wb_f.sheetnames}, formula_errors={err_count}")
        if err_count:
            raise ValueError(f"Formula errors found in {path}")


if __name__ == "__main__":
    audit_workbooks()
