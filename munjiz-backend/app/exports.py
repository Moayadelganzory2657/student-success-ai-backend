"""Publication exports for مُنجِز: RTL Excel workbook + research abstract.

The XLSX writer is hand-rolled (zipfile + SpreadsheetML + shared strings)
so the backend gains no new dependency. Sheets are right-to-left with a
frozen header row. The abstract is assembled only from live KPIs and the
live evaluation numbers — no invented statistics.
"""

from __future__ import annotations

import io
import zipfile
from collections import Counter
from datetime import date
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.config import Settings
from app.intelligence import (data_quality_payload, evaluation_payload,
                              is_open, risk_payload, workload_payload)
from app.store import Store, is_overdue, normalize_status, public_task

# ------------------------------------------------------------ XLSX (manual)

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>{sheets}<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>"""

_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"""

_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF0B3B39"/><bgColor rgb="FF0B3B39"/></patternFill></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment horizontal="right" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="right" vertical="center" wrapText="1"/></xf></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>"""


def _col_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def build_xlsx(sheets: list[tuple[str, list[list[Any]], list[float]]]) -> bytes:
    """sheets: [(name, rows, column_widths)] — first row is the header."""
    shared: list[str] = []
    shared_index: dict[str, int] = {}
    total_strings = 0

    def string_id(value: str) -> int:
        nonlocal total_strings
        total_strings += 1
        if value not in shared_index:
            shared_index[value] = len(shared)
            shared.append(value)
        return shared_index[value]

    sheet_xmls: list[str] = []
    for _name, rows, widths in sheets:
        cols = "".join(
            f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths))
        row_xmls = []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, value in enumerate(row):
                ref = f"{_col_letter(c)}{r}"
                style = 1 if r == 1 else 0
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    cells.append(f'<c r="{ref}" s="{style}"><v>{value}</v></c>')
                elif value is None or value == "":
                    cells.append(f'<c r="{ref}" s="{style}"/>')
                else:
                    cells.append(
                        f'<c r="{ref}" s="{style}" t="s">'
                        f"<v>{string_id(str(value))}</v></c>")
            row_xmls.append(f'<row r="{r}">{"".join(cells)}</row>')
        sheet_xmls.append(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<worksheet xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main">'
            '<sheetViews><sheetView workbookViewId="0" rightToLeft="1">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
            'state="frozen"/><selection pane="bottomLeft" activeCell="A2" '
            'sqref="A2"/></sheetView></sheetViews>'
            f"<cols>{cols}</cols>"
            f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>')

    workbook_sheets = "".join(
        f'<sheet name="{xml_escape(name, {chr(34): "&quot;"})}" '
        f'sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i, (name, _rows, _w) in enumerate(sheets))
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships">'
        '<workbookViews><workbookView rightToLeft="1"/></workbookViews>'
        f"<sheets>{workbook_sheets}</sheets></workbook>")
    rels = "".join(
        f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.'
        f'org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i + 1}.xml"/>'
        for i in range(len(sheets)))
    rels += (f'<Relationship Id="rId{len(sheets) + 1}" '
             'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
             'relationships/sharedStrings" Target="sharedStrings.xml"/>'
             f'<Relationship Id="rId{len(sheets) + 2}" '
             'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
             'relationships/styles" Target="styles.xml"/>')
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
        f'2006/relationships">{rels}</Relationships>')
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/'
        f'main" count="{total_strings}" uniqueCount="{len(shared)}">'
        + "".join(f'<si><t xml:space="preserve">{xml_escape(s)}</t></si>'
                  for s in shared) + "</sst>")
    content_types = _CONTENT_TYPES.format(sheets="".join(
        f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.'
        'spreadsheetml.worksheet+xml"/>' for i in range(len(sheets))))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", _ROOT_RELS)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/sharedStrings.xml", shared_xml)
        archive.writestr("xl/styles.xml", _STYLES)
        for i, sheet_xml in enumerate(sheet_xmls):
            archive.writestr(f"xl/worksheets/sheet{i + 1}.xml", sheet_xml)
    return buffer.getvalue()


# ------------------------------------------------------------- KPI snapshot

def kpi_snapshot(store: Store, today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    tasks = [t for t in store.tasks.values()
             if normalize_status(t.get("status")) != "ملغاة"]
    done = sum(1 for t in tasks
               if normalize_status(t.get("status")) == "منجزة")
    overdue = sum(1 for t in tasks if is_overdue(t, today))
    return {
        "meetings": len(store.meetings), "tasks": len(tasks), "done": done,
        "overdue": overdue,
        "open": sum(1 for t in tasks if is_open(t)),
        "people": len(store.people), "decisions": len(store.decisions),
        "environments": sorted({str(t.get("environment") or "")
                                for t in tasks if t.get("environment")}),
        "completion_rate": round(100 * done / len(tasks), 1) if tasks else 0.0,
        "by_status": dict(Counter(
            public_task(t, today)["effective_status"] for t in tasks)),
    }


def publication_xlsx(store: Store, settings: Settings) -> bytes:
    today = date.today()
    kpis = kpi_snapshot(store, today)
    evaluation = evaluation_payload(settings, include_gemini=False)
    fallback = evaluation["fallback"]
    workload = workload_payload(store, today)
    risks = risk_payload(store, today)
    quality = data_quality_payload(store, today)

    summary_rows: list[list[Any]] = [
        ["المؤشر", "القيمة", "ملاحظة"],
        ["تاريخ التصدير", today.isoformat(), "تصدير حي من بيانات مُنجِز الحالية"],
        ["الاجتماعات", kpis["meetings"], ""],
        ["المهام (دون الملغاة)", kpis["tasks"], ""],
        ["المهام المنجزة", kpis["done"], ""],
        ["نسبة الإنجاز %", kpis["completion_rate"], ""],
        ["المهام المتأخرة", kpis["overdue"], ""],
        ["المهام المفتوحة", kpis["open"], ""],
        ["القرارات", kpis["decisions"], ""],
        ["الأشخاص", kpis["people"], ""],
        ["البيئات", "، ".join(kpis["environments"]), ""],
        ["دقة الاستخراج الحتمي %", fallback["overall"]["precision"],
         "على المجموعة الذهبية (3 اجتماعات محاكاة)"],
        ["استدعاء الاستخراج الحتمي %", fallback["overall"]["recall"],
         "على المجموعة الذهبية (3 اجتماعات محاكاة)"],
        ["F1 الاستخراج الحتمي %", fallback["overall"]["f1"],
         "على المجموعة الذهبية (3 اجتماعات محاكاة)"],
        ["درجة جودة البيانات", quality["score"], quality["note_ar"]],
        ["متوسط عبء العمل", workload["average_load"],
         workload["methodology_ar"]],
    ]
    task_rows: list[list[Any]] = [[
        "المعرّف", "المهمة", "المسؤول", "الموعد", "الأولوية", "الحالة",
        "الحالة الفعلية", "البيئة", "الاجتماع", "أُنشئت", "أُنجزت"]]
    for task in sorted(store.tasks.values(),
                       key=lambda t: str(t.get("id", ""))):
        pub = public_task(task, today)
        task_rows.append([pub["id"], pub["title"], pub["owner"],
                          pub["due_date"], pub["priority"], pub["status"],
                          pub["effective_status"], pub["environment"],
                          pub["meeting_id"], pub["created_at"],
                          pub["completed_at"]])
    meeting_rows: list[list[Any]] = [[
        "المعرّف", "العنوان", "التاريخ", "البيئة", "الحالة", "الحضور",
        "عدد القرارات", "ذكاء اصطناعي", "النموذج"]]
    for meeting in sorted(store.meetings.values(),
                          key=lambda m: str(m.get("id", ""))):
        meeting_rows.append([
            meeting.get("id", ""), meeting.get("title", ""),
            meeting.get("date", ""), meeting.get("environment", ""),
            meeting.get("status", ""),
            "، ".join(meeting.get("participants") or []),
            len(meeting.get("decisions") or []),
            "نعم" if meeting.get("ai_used") else "لا",
            meeting.get("model", "")])
    quality_rows: list[list[Any]] = [[
        "النطاق", "الدقة %", "الاستدعاء %", "F1 %", "صحيحة TP", "زائفة FP",
        "فائتة FN", "المتوقع", "المستخرج"]]
    overall = fallback["overall"]
    quality_rows.append(["المهام — الإجمالي", overall["precision"],
                         overall["recall"], overall["f1"], overall["tp"],
                         overall["fp"], overall["fn"],
                         evaluation["dataset"]["expected_tasks"],
                         overall["tp"] + overall["fp"]])
    for row in fallback["by_environment"]:
        quality_rows.append([f"المهام — {row['environment']}",
                             row["precision"], row["recall"], row["f1"],
                             row["tp"], row["fp"], row["fn"],
                             row["expected"], row["predicted"]])
    dec = fallback["decisions"]
    quality_rows.append(["القرارات — الإجمالي", dec["precision"],
                         dec["recall"], dec["f1"], dec["tp"], dec["fp"],
                         dec["fn"], evaluation["dataset"]["expected_decisions"],
                         dec["tp"] + dec["fp"]])
    quality_rows.append(["ملاحظة", evaluation["dataset"]["note_ar"],
                         "", "", "", "", "", "", ""])
    workload_rows: list[list[Any]] = [[
        "الشخص", "البيئة", "مفتوحة", "متأخرة", "مستحقة اليوم",
        "عالية الأولوية", "منجزة", "درجة العبء", "المستوى", "تنبيهات"]]
    for person in workload["people"]:
        workload_rows.append([
            person["name"], person["environment"], person["open"],
            person["overdue"], person["due_today"], person["high_priority"],
            person["done"], person["load_score"], person["level"],
            "؛ ".join(person["flags"])])
    risk_rows: list[list[Any]] = [[
        "المعرّف", "المهمة", "المسؤول", "الموعد", "الأولوية", "الحالة",
        "البيئة", "درجة المخاطرة", "المستوى", "أيام حتى الاستحقاق",
        "العوامل"]]
    for task in risks["tasks"]:
        risk_rows.append([
            task["id"], task["title"], task["owner"], task["due_date"],
            task["priority"], task["status"], task["environment"],
            task["risk_score"], task["level"],
            task["days_to_due"] if task["days_to_due"] is not None else "",
            "؛ ".join(f"{d['label_ar']} (+{d['points']})"
                      for d in task["drivers"])])
    return build_xlsx([
        ("ملخص", summary_rows, [30, 18, 60]),
        ("المهام", task_rows, [12, 46, 20, 13, 11, 13, 13, 12, 12, 13, 13]),
        ("الاجتماعات", meeting_rows, [12, 48, 13, 12, 11, 42, 13, 12, 20]),
        ("جودة_الاستخراج", quality_rows, [26, 12, 13, 11, 11, 11, 11, 11, 11]),
        ("عبء_العمل", workload_rows, [22, 12, 10, 10, 13, 13, 10, 12, 11, 52]),
        ("المخاطر", risk_rows, [12, 44, 20, 13, 11, 13, 12, 14, 11, 16, 60]),
    ])


# ----------------------------------------------------------------- abstract

def abstract_payload(store: Store, settings: Settings) -> dict[str, Any]:
    """Arabic + English abstract from live KPIs and evaluation only."""
    kpis = kpi_snapshot(store)
    evaluation = evaluation_payload(settings, include_gemini=False)
    overall = evaluation["fallback"]["overall"]
    decisions = evaluation["fallback"]["decisions"]
    dataset = evaluation["dataset"]
    env_ar = "، ".join(kpis["environments"]) or "غير محددة"
    abstract_ar = (
        "يقدّم هذا العمل «مُنجِز»، نظامَ إدارة التزامات وقرارات عربيًا يحوّل نصوص "
        "الاجتماعات إلى قرارات ومهام بمسؤولين ومواعيد، مع مراجعة واعتماد "
        "بشريين قبل إنشاء أي مهمة أو إرسال أي تذكير. يعمل النظام بمستخرج "
        "حتمي بديل عند غياب نموذج لغوي، وباستخراج مهيكل عبر Gemini عند "
        "تهيئته، ويتتبع المهام حتى الإغلاق مع مؤشرات عبء عمل ومخاطرة "
        "شفافة العوامل وجدولة أسبوعية بكتل تركيز. "
        f"في البيانات الحالية للنظام {kpis['meetings']} اجتماعًا و"
        f"{kpis['tasks']} مهمة ({kpis['done']} منجزة بنسبة إنجاز "
        f"{kpis['completion_rate']}%، و{kpis['overdue']} متأخرة) و"
        f"{kpis['decisions']} قرارًا عبر بيئات: {env_ar}. "
        f"وقُيّم الاستخراج الحتمي حيًّا على مجموعة ذهبية مُعلَّمة يدويًا من "
        f"{dataset['meetings']} اجتماعات محاكاة ({dataset['expected_tasks']} "
        f"مهمة متوقعة و{dataset['expected_decisions']} قرارات متوقعة) فبلغت "
        f"الدقة {overall['precision']}% والاستدعاء {overall['recall']}% "
        f"وF1 ‏{overall['f1']}% للمهام، وF1 ‏{decisions['f1']}% للقرارات. "
        "تُفسَّر هذه الأرقام بوصفها إثبات مفهوم على عينة محاكاة صغيرة صريحة "
        "الصياغة، لا تقديرًا للأداء على اجتماعات حقيقية، ويبقى الاعتماد "
        "البشري بوابةَ الجودة الأساسية قبل التنفيذ."
    )
    abstract_en = (
        "This work presents Munjiz, an Arabic commitment-and-decision management system "
        "that turns meeting transcripts into evidenced commitments and decisions "
        "with owners and due dates, gated by human review and approval "
        "before any task is created or reminder sent. It runs a "
        "deterministic fallback extractor when no language model is "
        "configured and structured Gemini extraction when one is, then "
        "tracks tasks to closure with transparent workload and risk scores "
        "and weekly focus-block scheduling. "
        f"The system's current data holds {kpis['meetings']} meetings and "
        f"{kpis['tasks']} tasks ({kpis['done']} done, a "
        f"{kpis['completion_rate']}% completion rate, {kpis['overdue']} "
        f"overdue) and {kpis['decisions']} decisions across "
        f"{len(kpis['environments'])} environments. "
        f"The deterministic extractor was evaluated live on a hand-labelled "
        f"gold set of {dataset['meetings']} simulated meetings "
        f"({dataset['expected_tasks']} expected tasks, "
        f"{dataset['expected_decisions']} expected decisions), reaching "
        f"{overall['precision']}% precision, {overall['recall']}% recall "
        f"and {overall['f1']}% F1 on tasks, with {decisions['f1']}% F1 on "
        "decisions. These figures are a proof of concept on a small, "
        "explicitly phrased simulated sample, not an estimate of "
        "performance on real meetings; human approval remains the primary "
        "quality gate before execution."
    )
    return {
        "abstract_ar": abstract_ar,
        "abstract_en": abstract_en,
        "keywords_ar": ["إدارة الالتزامات والقرارات", "استخراج المهام من الاجتماعات",
                        "معالجة اللغة العربية", "الإنسان في الحلقة",
                        "عبء العمل", "مخاطر المهام", "متابعة القرارات"],
        "keywords_en": ["commitment management system",
                        "meeting task extraction",
                        "Arabic natural language processing",
                        "human in the loop", "workload balancing",
                        "task risk scoring", "decision tracking"],
    }
