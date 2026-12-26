from pathlib import Path
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.worksheet.datavalidation import DataValidation

base = Path(r"D:\مشروع ريهام\Riyadh_Schools_AI_MBA_Project\03_البيانات\البيانات_النظيفة")
sample_df = pd.read_csv(base / "sample_upload_template.csv").head(10)
out_path = base / "Student_Success_AI_Data_GoogleSheet_Template.xlsx"

wb = openpyxl.Workbook()

# 1. Students tab
ws1 = wb.active
ws1.title = "Students"
header_fill = PatternFill("solid", fgColor="0F2547")
header_font = Font(color="FFFFFF", bold=True, size=10)
cols = list(sample_df.columns)
ws1.append(cols)
for i in range(1, len(cols) + 1):
    c = ws1.cell(row=1, column=i)
    c.fill = header_fill
    c.font = header_font
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws1.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(12, len(cols[i - 1]) + 4)

for row in sample_df.itertuples(index=False):
    ws1.append(list(row))
ws1.freeze_panes = "A2"

dropdowns = {
    "subject": '"Math,Portuguese"',
    "sex": '"F,M"',
    "address": '"U,R"',
    "schoolsup": '"yes,no"',
    "famsup": '"yes,no"',
    "paid": '"yes,no"',
    "activities": '"yes,no"',
    "nursery": '"yes,no"',
    "higher": '"yes,no"',
    "internet": '"yes,no"',
    "romantic": '"yes,no"',
}
for col_name, formula in dropdowns.items():
    if col_name in cols:
        col_letter = openpyxl.utils.get_column_letter(cols.index(col_name) + 1)
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        ws1.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}500")

# 2. AI_Intervention_Sync tab
ws2 = wb.create_sheet(title="AI_Intervention_Sync")
sync_cols = [
    "student_id", "prediction_mode", "risk_probability", "risk_percent",
    "risk_level", "top_driver_1", "top_driver_2", "improvement_plan_summary",
    "source_citations", "review_status", "specialist_notes", "synced_at",
]
ws2.append(sync_cols)
sync_fill = PatternFill("solid", fgColor="0D9488")
for i in range(1, len(sync_cols) + 1):
    c = ws2.cell(row=1, column=i)
    c.fill = sync_fill
    c.font = header_font
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws2.column_dimensions[openpyxl.utils.get_column_letter(i)].width = 22
ws2.freeze_panes = "A2"
dv_status = DataValidation(
    type="list", formula1='"Pending Review,Approved,Modified,In Progress"', allow_blank=True
)
ws2.add_data_validation(dv_status)
dv_status.add("J2:J500")

# 3. Arabic instructions tab
ws3 = wb.create_sheet(title="دليل_الاستخدام")
ws3.sheet_view.rightToLeft = True
guide_rows = [
    ["الخطوة", "التعليمات"],
    ["1", "ارفع هذا الملف إلى Google Drive ثم افتحه باستخدام Google Sheets (File → Save as Google Sheets)."],
    ["2", "أدخل بيانات الطلاب في ورقة Students باستخدام معرّفات مجهّلة فقط (STU-XXXX) — ممنوع وضع أي أسماء أو أرقام هواتف أو هويات (PDPL)."],
    ["3", "انسخ Spreadsheet ID من رابط Google Sheet وضعه في صفحة مزامنة Google Sheets داخل Lovable (/sheets)."],
    ["4", "تأكد أن اسم ورقة الاستيراد Students واسم ورقة التصدير AI_Intervention_Sync."],
    ["5", "للربط المباشر: فعّل Google Sheets API وGoogle Drive API وشارك الجدول بصلاحية Editor مع بريد حساب الخدمة (Service Account)."],
    ["6", "البديل الفوري: يمكنك تنزيل الجدول بصيغة CSV/XLSX ورفعه مباشرةً في القسم السفلي من صفحة /sheets في Lovable."],
]
for r_idx, r in enumerate(guide_rows, start=1):
    ws3.append(r)
    if r_idx == 1:
        for c_idx in (1, 2):
            cell = ws3.cell(row=1, column=c_idx)
            cell.fill = header_fill
            cell.font = header_font
ws3.column_dimensions["A"].width = 14
ws3.column_dimensions["B"].width = 95

wb.save(out_path)
print("SAVED:", out_path, "SIZE:", out_path.stat().st_size)
