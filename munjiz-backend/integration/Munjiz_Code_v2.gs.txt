/**
 * مُنجِز — مساعد العمليات الإدارية بالذكاء الاصطناعي
 * Apps Script bound to the operational Google Sheet (plan §7–§8).
 *
 * Sheets: لوحة_المؤشرات / الاجتماعات / المهام / الأشخاص / جهات_الاتصال /
 *   القرارات / الدعوات / سجل_التدقيق / سجل_الويب_هوك / القوائم_والدليل
 * Webhook (doPost JSON {action, token, ...}) actions:
 *   health, send_login_code, verify_login_code,
 *   upsert_meetings/get_meetings, upsert_tasks/get_tasks/delete_task,
 *   upsert_people/get_people, upsert_contacts/get_contacts,
 *   upsert_decisions/get_decisions, upsert_invites/get_invites,
 *   append_audit/get_audit, append_webhook_log/get_webhook_log,
 *   send_reminders, create_calendar_events, get_calendar_events,
 *   weekly_email
 * v2: setupWorkbook() is idempotent and preserves data rows — it only
 * (re)applies headers/formatting/validations/charts/dashboard/guide.
 *
 * Setup:
 *   1. Extensions > Apps Script, paste this file.
 *   2. Project Settings > Script Properties:
 *        SYNC_TOKEN   = long random secret (same value as backend SYNC_TOKEN)
 *        ADMIN_EMAILS = comma-separated admin emails (weekly report recipients)
 *   3. Run setupWorkbook() once (safe to re-run after upgrades), then installWeeklyTrigger() once.
 *   4. Deploy > Web app: execute as Me, access "Anyone with the link".
 *      Put the /exec URL in backend APPS_SCRIPT_WEBHOOK_URL.
 *
 * Privacy: people emails are stored by design (login codes + reminders).
 * National IDs / passports etc. are rejected by the PII guard below.
 * Login codes are stored only as SHA-256 hashes with expiry + attempt cap.
 */

var CONFIG = {
  brand: 'مُنجِز',
  tagline: 'من اجتماعٍ ينتهي… إلى إنجازٍ يُتابَع',
  colors: { deepTeal: '#0B3B39', teal: '#14919B', gold: '#E9B44C', ink: '#10201F' },
  maxRowsPerRequest: 500,
  loginCodeTtlSeconds: 600,
  loginCodeMaxAttempts: 5,
  loginCodeResendCooldownSeconds: 60
};

var ROLE_AR = { admin: 'إدارة', member: 'عضو', viewer: 'مراقب' };
var ENVIRONMENTS = ['تعليم', 'مبيعات', 'حكومي', 'عام'];
var TASK_STATUSES = ['جديدة', 'قيد التنفيذ', 'منجزة', 'متأخرة', 'ملغاة'];
var PRIORITIES = ['عالية', 'متوسطة', 'منخفضة'];
var MEETING_STATUSES = ['مسودة', 'معتمد'];
var DECISION_STATUSES = ['معتمد', 'مؤجل', 'ملغي'];
var RECURRENCES = ['يومي', 'أسبوعي', 'شهري'];
var TASK_SOURCES = ['اجتماع', 'بريد', 'تفريغ اجتماع', 'تقويم', 'واتساب', 'يدوي'];
var INVITE_STATUSES = ['قيد الانتظار', 'مقبولة', 'منتهية'];
var ROLES_AR = ['إدارة', 'عضو', 'مراقب'];

// Field definitions: [machineKey, Arabic header, column width]
var SHEETS = {
  meetings: {
    name: 'الاجتماعات', tabColor: CONFIG.colors.deepTeal, key: 'id',
    fields: [
      ['id', 'المعرّف', 12], ['title', 'العنوان', 42], ['date', 'التاريخ', 13],
      ['environment', 'البيئة', 12], ['participants', 'الحضور', 36],
      ['transcript', 'النص الأصلي', 60], ['summary', 'الملخص', 50],
      ['decisions', 'القرارات', 44], ['risks', 'المخاطر', 36],
      ['status', 'الحالة', 11], ['ai_used', 'ذكاء اصطناعي', 12],
      ['model', 'النموذج', 20], ['created_at', 'أُنشئ في', 13],
      ['updated_at', 'حُدّث في', 13], ['approved_at', 'اعتُمد في', 13],
      ['source', 'المصدر', 14], ['calendar_event_id', 'حدث التقويم', 20],
      ['attachments', 'المرفقات', 40]
    ],
    validations: { status: MEETING_STATUSES, environment: ENVIRONMENTS,
                   source: TASK_SOURCES }
  },
  tasks: {
    name: 'المهام', tabColor: CONFIG.colors.teal, key: 'id',
    fields: [
      ['id', 'المعرّف', 12], ['meeting_id', 'الاجتماع', 12],
      ['title', 'المهمة', 46], ['owner', 'المسؤول', 20],
      ['due_date', 'الموعد النهائي', 14], ['priority', 'الأولوية', 11],
      ['status', 'الحالة', 14], ['environment', 'البيئة', 12],
      ['description', 'الوصف', 36], ['calendar_event_id', 'حدث التقويم', 20],
      ['created_at', 'أُنشئ في', 13], ['updated_at', 'حُدّث في', 13],
      ['completed_at', 'أُنجزت في', 13], ['recurrence', 'التكرار', 11],
      ['blocked_by', 'محجوبة بواسطة', 18],
      ['parent_task_id', 'المهمة الأم', 12],
      ['focus_block', 'كتلة التركيز', 26], ['source', 'المصدر', 14],
      ['attachments', 'المرفقات', 40], ['comments', 'التعليقات', 44],
      ['activity', 'سجل النشاط', 44],
      ['next_occurrence_id', 'التكرار التالي', 14]
    ],
    validations: { status: TASK_STATUSES, priority: PRIORITIES,
                   environment: ENVIRONMENTS, recurrence: RECURRENCES,
                   source: TASK_SOURCES }
  },
  people: {
    name: 'الأشخاص', tabColor: CONFIG.colors.gold, key: 'email',
    fields: [
      ['name', 'الاسم', 26], ['email', 'البريد الإلكتروني', 32],
      ['role', 'الدور', 12], ['environment', 'البيئة', 14]
    ],
    validations: { role: ROLES_AR, environment: ENVIRONMENTS }
  },
  decisions: {
    name: 'القرارات', tabColor: CONFIG.colors.teal, key: 'id',
    fields: [
      ['id', 'المعرّف', 12], ['meeting_id', 'الاجتماع', 12],
      ['text', 'نص القرار', 64], ['status', 'الحالة', 11],
      ['created_at', 'التاريخ', 13]
    ],
    validations: { status: DECISION_STATUSES }
  },
  audit: {
    name: 'سجل_التدقيق', tabColor: CONFIG.colors.ink, key: null,
    fields: [
      ['time', 'الوقت', 22], ['actor', 'المستخدم', 28], ['role', 'الدور', 12],
      ['action', 'الإجراء', 26], ['target', 'الهدف', 22], ['details', 'التفاصيل', 60]
    ],
    validations: {}
  },
  invites: {
    name: 'الدعوات', tabColor: CONFIG.colors.gold, key: 'id',
    fields: [
      ['id', 'المعرّف', 12], ['email', 'البريد الإلكتروني', 32],
      ['role', 'الدور', 12], ['environment', 'البيئة', 14],
      ['status', 'الحالة', 14], ['created_at', 'أُنشئت في', 13],
      ['accepted_at', 'قُبلت في', 13]
    ],
    validations: { role: ROLES_AR, environment: ENVIRONMENTS,
                   status: INVITE_STATUSES }
  },
  contacts: {
    name: 'جهات_الاتصال', tabColor: CONFIG.colors.teal, key: 'email',
    fields: [
      ['name', 'الاسم', 26], ['email', 'البريد الإلكتروني', 32],
      ['role', 'الدور', 12], ['environment', 'البيئة', 14],
      ['sync_note', 'ملاحظة المزامنة', 44]
    ],
    validations: { role: ROLES_AR, environment: ENVIRONMENTS }
  },
  webhook_log: {
    name: 'سجل_الويب_هوك', tabColor: CONFIG.colors.ink, key: null,
    fields: [
      ['time', 'الوقت', 22], ['event', 'الحدث', 22],
      ['task_id', 'المهمة', 12], ['test_mode', 'وضع الاختبار', 13],
      ['delivered', 'سُلّم', 10], ['status_code', 'رمز HTTP', 11],
      ['error', 'الخطأ', 26]
    ],
    validations: {}
  }
};
var DASHBOARD_SHEET = 'لوحة_المؤشرات';
var GUIDE_SHEET = 'القوائم_والدليل';
var CONTACTS_SYNC_NOTE = 'مرآة تلقائية من ورقة «الأشخاص» — حرّر الأشخاص هناك، ' +
  'وتُحدّث هذه الورقة عند كل مزامنة أو تشغيل setupWorkbook.';
var ARRAY_FIELDS = { participants: true, decisions: true, risks: true,
                     blocked_by: true };
var JSON_FIELDS = { attachments: true, comments: true, activity: true,
                    focus_block: true };
var DATE_FIELDS = { date: true, due_date: true, created_at: true,
                    updated_at: true, approved_at: true,
                    completed_at: true, accepted_at: true };
var WRAP_FIELDS = { transcript: true, summary: true, decisions: true,
                    risks: true, description: true, details: true,
                    text: true, comments: true, activity: true,
                    attachments: true, participants: true,
                    sync_note: true };
var PII_KEY_RE = /national|passport|iqama|ssn|identity_number|هوية|جواز|إقامة/i;

// ------------------------------------------------------------------ helpers

function jsonOut_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function scriptProp_(name) {
  return PropertiesService.getScriptProperties().getProperty(name) || '';
}

function adminEmails_() {
  return scriptProp_('ADMIN_EMAILS').split(',')
    .map(function (e) { return e.trim().toLowerCase(); })
    .filter(function (e) { return e; });
}

function spreadsheet_() {
  return SpreadsheetApp.getActiveSpreadsheet();
}

function getOrCreateSheet_(def) {
  var ss = spreadsheet_();
  var sheet = ss.getSheetByName(def.name);
  if (!sheet) sheet = ss.insertSheet(def.name);
  return sheet;
}

function headerRow_(def) {
  return def.fields.map(function (f) { return f[1]; });
}

function colIndex_(def, key) {
  for (var i = 0; i < def.fields.length; i++) {
    if (def.fields[i][0] === key) return i;
  }
  return -1;
}

function colLetter_(index0) {
  var n = index0 + 1, s = '';
  while (n > 0) {
    var r = (n - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

function formatCellDate_(value) {
  if (value instanceof Date) {
    return Utilities.formatDate(value, Session.getScriptTimeZone(), 'yyyy-MM-dd');
  }
  return value == null ? '' : String(value);
}

/** Record (machine keys) -> sheet row values (Arabic display values). */
function recordToRow_(def, record) {
  return def.fields.map(function (f) {
    var key = f[0], value = record[key];
    if (value == null) return '';
    if (ARRAY_FIELDS[key]) {
      return Array.isArray(value) ? value.join('؛ ') : String(value);
    }
    if (JSON_FIELDS[key]) {
      return typeof value === 'string' ? value : JSON.stringify(value);
    }
    if (DATE_FIELDS[key]) {
      var m = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
      // Real date cells so dashboard COUNTIFS/TODAY() formulas work.
      if (m) return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
      return String(value);
    }
    if (key === 'ai_used' || key === 'test_mode' || key === 'delivered') {
      return value ? 'نعم' : 'لا';
    }
    if (key === 'role') return ROLE_AR[value] || String(value);
    return value;
  });
}

/** Sheet row values -> record with machine keys. */
function rowToRecord_(def, row) {
  var record = {};
  def.fields.forEach(function (f, i) {
    var key = f[0], value = row[i];
    if (ARRAY_FIELDS[key]) {
      record[key] = String(value || '').split(/[؛;\n]/)
        .map(function (s) { return s.trim(); })
        .filter(function (s) { return s; });
    } else if (JSON_FIELDS[key]) {
      var text = String(value || '').trim();
      if (!text) { record[key] = key === 'focus_block' ? null : []; }
      else {
        try { record[key] = JSON.parse(text); }
        catch (e) { record[key] = key === 'focus_block' ? null : []; }
      }
    } else if (key === 'ai_used' || key === 'test_mode' ||
               key === 'delivered') {
      record[key] = value === 'نعم' || value === true;
    } else if (key === 'date' || key.indexOf('_date') >= 0 || key.indexOf('_at') >= 0) {
      record[key] = formatCellDate_(value);
    } else {
      record[key] = value == null ? '' : String(value);
    }
  });
  return record;
}

function readRecords_(def) {
  var sheet = getOrCreateSheet_(def);
  var lastRow = sheet.getLastRow();
  if (lastRow < 2) return [];
  var values = sheet.getRange(2, 1, lastRow - 1, def.fields.length).getValues();
  var records = [];
  values.forEach(function (row) {
    if (row.join('').trim() === '') return;
    records.push(rowToRecord_(def, row));
  });
  return records;
}

function guardPii_(records) {
  records.forEach(function (record) {
    Object.keys(record || {}).forEach(function (key) {
      if (PII_KEY_RE.test(key)) {
        throw new Error('pii_field_rejected: ' + key);
      }
    });
  });
}

/** Upsert records by def.key (people: email, falling back to name). */
function upsertRecords_(def, records) {
  records = (records || []).slice(0, CONFIG.maxRowsPerRequest);
  guardPii_(records);
  var sheet = getOrCreateSheet_(def);
  ensureHeaders_(sheet, def);
  var keyIdx = colIndex_(def, def.key);
  var existing = {};
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    var keys = sheet.getRange(2, keyIdx + 1, lastRow - 1, 1).getValues();
    var names = def.key === 'email'
      ? sheet.getRange(2, colIndex_(def, 'name') + 1, lastRow - 1, 1).getValues()
      : null;
    keys.forEach(function (row, i) {
      var k = String(row[0] || '').trim().toLowerCase();
      if (!k && names) k = 'name:' + String(names[i][0] || '').trim();
      if (k) existing[k] = i + 2;
    });
  }
  var inserted = 0, updated = 0;
  records.forEach(function (record) {
    var k = String(record[def.key] || '').trim().toLowerCase();
    if (!k && def.key === 'email') k = 'name:' + String(record.name || '').trim();
    if (!k) return;
    var rowValues = recordToRow_(def, record);
    if (existing[k]) {
      sheet.getRange(existing[k], 1, 1, def.fields.length).setValues([rowValues]);
      updated++;
    } else {
      sheet.appendRow(rowValues);
      existing[k] = sheet.getLastRow();
      inserted++;
    }
  });
  return { inserted: inserted, updated: updated };
}

function ensureHeaders_(sheet, def) {
  var headers = headerRow_(def);
  var current = sheet.getRange(1, 1, 1, headers.length).getValues()[0];
  if (current.join('|') !== headers.join('|')) {
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]);
  }
}

// ------------------------------------------------------------ workbook setup

function setupWorkbook() {
  var ss = spreadsheet_();
  Object.keys(SHEETS).forEach(function (name) {
    formatDataSheet_(SHEETS[name]);
  });
  syncContacts_();
  setupDashboard_();
  setupGuide_();
  setupNamedRanges_();
  updateSyncStatus_('setupWorkbook', true);
  var first = ss.getSheetByName(DASHBOARD_SHEET);
  if (first) ss.setActiveSheet(first);
  return 'تم إعداد مصنف مُنجِز (v2): لوحة_المؤشرات، الاجتماعات، المهام، ' +
    'الأشخاص، جهات_الاتصال، القرارات، الدعوات، سجل_التدقيق، ' +
    'سجل_الويب_هوك، القوائم_والدليل — دون المساس بالبيانات.';
}

/** Idempotent per-sheet formatting; data rows are never cleared. */
function formatDataSheet_(def) {
  var sheet = getOrCreateSheet_(def);
  var width = def.fields.length;
  sheet.setTabColor(def.tabColor);
  sheet.setRightToLeft(true);
  ensureHeaders_(sheet, def);
  formatHeaderRow_(sheet, width);
  sheet.setFrozenRows(1);
  sheet.setFrozenColumns(1);
  def.fields.forEach(function (f, i) {
    sheet.setColumnWidth(i + 1, f[2] * 7);
    var range = sheet.getRange(2, i + 1, 1000, 1);
    range.setVerticalAlignment('top');
    if (WRAP_FIELDS[f[0]]) range.setWrap(true);
    if (DATE_FIELDS[f[0]]) range.setNumberFormat('yyyy-mm-dd');
  });
  try {
    var filter = sheet.getFilter();
    if (filter) filter.remove();
    sheet.getRange(1, 1, Math.max(sheet.getMaxRows(), 2), width)
      .createFilter();
  } catch (e) { /* filter is cosmetic */ }
  // Arabic dropdowns for every enum column + date/email validation.
  Object.keys(def.validations).forEach(function (key) {
    var col = colIndex_(def, key) + 1;
    if (col < 1) return;
    var rule = SpreadsheetApp.newDataValidation()
      .requireValueInList(def.validations[key], true)
      .setAllowInvalid(true)
      .setHelpText('اختر قيمة من القائمة')
      .build();
    sheet.getRange(2, col, 1000, 1).setDataValidation(rule);
  });
  def.fields.forEach(function (f, i) {
    var builder = null;
    if (DATE_FIELDS[f[0]]) {
      builder = SpreadsheetApp.newDataValidation().requireDate();
    } else if (f[0] === 'email') {
      builder = SpreadsheetApp.newDataValidation().requireTextIsEmail();
    }
    if (builder) {
      sheet.getRange(2, i + 1, 1000, 1).setDataValidation(
        builder.setAllowInvalid(true).build());
    }
  });
  try {
    sheet.getBandings().forEach(function (b) { b.remove(); });
    sheet.getRange(2, 1, 1000, width)
      .applyRowBanding(SpreadsheetApp.BandingTheme.LIGHT_GREY, false, false);
  } catch (e) { /* banding is cosmetic */ }
  applyConditionalFormatting_(sheet, def);
  applyQualityColumns_(sheet, def);
  protectWarningOnly_(sheet, sheet.getRange(1, 1, 1, width),
                      'مُنجِز: ترويسة ' + def.name);
  applyPrintSetup_(sheet);
}

function applyPrintSetup_(sheet) {
  // Apps Script exposes no full page-setup API; apply what exists, safely.
  try {
    if (typeof sheet.setPrintTitleRows === 'function') {
      sheet.setPrintTitleRows(1);
    }
    if (typeof sheet.setPrintOrientation === 'function') {
      sheet.setPrintOrientation('LANDSCAPE');
    }
    if (typeof sheet.setPrintFitToWidth === 'function') {
      sheet.setPrintFitToWidth(true);
    }
  } catch (e) { /* print setup is best-effort */ }
}

/** Warning-only protection (never locks the owner out). Idempotent. */
function protectWarningOnly_(sheet, range, description) {
  try {
    sheet.getProtections(SpreadsheetApp.ProtectionType.RANGE)
      .forEach(function (protection) {
        if (String(protection.getDescription() || '')
            .indexOf('مُنجِز:') === 0) {
          protection.remove();
        }
      });
    range.protect().setDescription(description).setWarningOnly(true);
  } catch (e) { /* protection is best-effort */ }
}

function applyConditionalFormatting_(sheet, def) {
  var width = def.fields.length;
  var rules = [];
  function rule(range, formula, bg, font) {
    var builder = SpreadsheetApp.newConditionalFormatRule()
      .whenFormulaSatisfied(formula).setBackground(bg)
      .setRanges([range]);
    if (font) builder.setFontColor(font);
    rules.push(builder.build());
  }
  var all = sheet.getRange(2, 1, 1000, width);
  if (def === SHEETS.tasks) {
    var st = colLetter_(colIndex_(def, 'status'));
    var due = colLetter_(colIndex_(def, 'due_date'));
    var pr = colLetter_(colIndex_(def, 'priority'));
    var dueVal = 'IFERROR(DATEVALUE($' + due + '2),$' + due + '2)';
    rule(all, 'AND($' + due + '2<>"",' + dueVal + '<TODAY(),$' + st +
         '2<>"منجزة",$' + st + '2<>"ملغاة")', '#F8D7D7', '#7A1F1F');
    rule(all, 'AND($' + due + '2<>"",' + dueVal + '=TODAY(),$' + st +
         '2<>"منجزة",$' + st + '2<>"ملغاة")', '#FBEBC8', '#6B4E00');
    rule(all, '$' + st + '2="منجزة"', '#D3ECEA', '#0B3B39');
    rule(all, '$' + st + '2="ملغاة"', '#E8E8E8', '#777777');
    var prRange = sheet.getRange(2, colIndex_(def, 'priority') + 1, 1000, 1);
    rule(prRange, '$' + pr + '2="عالية"', '#C0392B', '#FFFFFF');
    rule(prRange, '$' + pr + '2="متوسطة"', '#E9B44C', '#10201F');
    rule(prRange, '$' + pr + '2="منخفضة"', '#DDE8E6', '#0B3B39');
  } else if (def === SHEETS.meetings) {
    var ms = colLetter_(colIndex_(def, 'status'));
    rule(all, '$' + ms + '2="معتمد"', '#D3ECEA', '#0B3B39');
    rule(all, '$' + ms + '2="مسودة"', '#FBEBC8', '#6B4E00');
  } else if (def === SHEETS.invites) {
    var is = colLetter_(colIndex_(def, 'status'));
    rule(all, '$' + is + '2="قيد الانتظار"', '#FBEBC8', '#6B4E00');
    rule(all, '$' + is + '2="مقبولة"', '#D3ECEA', '#0B3B39');
  } else if (def === SHEETS.audit) {
    var act = colLetter_(colIndex_(def, 'action'));
    rule(all, 'ISNUMBER(SEARCH("حذف",$' + act + '2))', '#F8D7D7', '#7A1F1F');
    rule(all, 'ISNUMBER(SEARCH("دخول",$' + act + '2))', '#D3ECEA', '#0B3B39');
  } else if (def === SHEETS.webhook_log) {
    var err = colLetter_(colIndex_(def, 'error'));
    rule(all, '$' + err + '2<>""', '#F8D7D7', '#7A1F1F');
  }
  try { sheet.setConditionalFormatRules(rules); } catch (e) { /* cosmetic */ }
}

/** Extra formula columns (beyond synced fields): data-quality flags and a
 *  clickable first-attachment hyperlink. Overwritten idempotently. */
function applyQualityColumns_(sheet, def) {
  var width = def.fields.length;
  var rows = Math.min(1000, Math.max(120, sheet.getLastRow() + 60));
  function extraColumn(offset, header, widthPx, formulas) {
    var col = width + offset;
    sheet.getRange(1, col).setValue(header)
      .setBackground(CONFIG.colors.gold).setFontColor(CONFIG.colors.ink)
      .setFontWeight('bold').setHorizontalAlignment('center');
    sheet.setColumnWidth(col, widthPx);
    sheet.getRange(2, col, rows, 1).setFormulas(formulas)
      .setWrap(true).setVerticalAlignment('top');
  }
  function colOf(key) { return colLetter_(colIndex_(def, key)); }
  if (def === SHEETS.tasks) {
    var title = colOf('title'), owner = colOf('owner'), due = colOf('due_date');
    var status = colOf('status'), attach = colOf('attachments');
    var quality = [], links = [];
    for (var r = 2; r < 2 + rows; r++) {
      quality.push(['=IF($A' + r + '="","",TEXTJOIN("؛ ",TRUE,' +
        'IF(COUNTIFS($' + title + '$2:$' + title + '$2000,$' + title + r +
        ',$' + owner + '$2:$' + owner + '$2000,$' + owner + r +
        ')>1,"مكررة محتملة",""),' +
        'IF($' + owner + r + '="","بلا مسؤول",""),' +
        'IF($' + due + r + '="","بلا موعد",""),' +
        'IF(AND($' + due + r + '<>"",IFERROR(DATEVALUE($' + due + r +
        '),$' + due + r + ')<TODAY(),$' + status + r + '<>"منجزة",$' +
        status + r + '<>"ملغاة"),"متأخرة","")))']);
      links.push(['=IFERROR(HYPERLINK(REGEXEXTRACT($' + attach + r +
        ',"https://[^\\" ]+"),"فتح المرفق"),"")']);
    }
    extraColumn(1, 'جودة_البيانات', 200, quality);
    extraColumn(2, 'رابط_أول_مرفق', 120, links);
  } else if (def === SHEETS.meetings) {
    var transcript = colOf('transcript'), summary = colOf('summary');
    var mAttach = colOf('attachments');
    var mQuality = [], mLinks = [];
    for (var mr = 2; mr < 2 + rows; mr++) {
      mQuality.push(['=IF($A' + mr + '="","",TEXTJOIN("؛ ",TRUE,' +
        'IF($' + transcript + mr + '="","بلا نص",""),' +
        'IF($' + summary + mr + '="","بلا ملخص","")))']);
      mLinks.push(['=IFERROR(HYPERLINK(REGEXEXTRACT($' + mAttach + mr +
        ',"https://[^\\" ]+"),"فتح المرفق"),"")']);
    }
    extraColumn(1, 'جودة_البيانات', 180, mQuality);
    extraColumn(2, 'رابط_أول_مرفق', 120, mLinks);
  } else if (def === SHEETS.people || def === SHEETS.contacts) {
    var emailCol = colOf('email');
    var pQuality = [];
    for (var pr2 = 2; pr2 < 2 + rows; pr2++) {
      pQuality.push(['=IF($' + emailCol + pr2 + '="","",TEXTJOIN("؛ ",TRUE,' +
        'IF(COUNTIF($' + emailCol + '$2:$' + emailCol + '$2000,$' +
        emailCol + pr2 + ')>1,"بريد مكرر",""),' +
        'IF(ISERROR(SEARCH("@",$' + emailCol + pr2 +
        ')),"بريد غير صالح","")))']);
    }
    extraColumn(1, 'جودة_البيانات', 180, pQuality);
  }
}

function formatHeaderRow_(sheet, width) {
  sheet.getRange(1, 1, 1, width)
    .setBackground(CONFIG.colors.deepTeal)
    .setFontColor('#FFFFFF')
    .setFontWeight('bold')
    .setFontSize(11)
    .setHorizontalAlignment('center')
    .setVerticalAlignment('middle')
    .setWrap(true);
  sheet.setRowHeight(1, 34);
}

function setupDashboard_() {
  var ss = spreadsheet_();
  var sheet = ss.getSheetByName(DASHBOARD_SHEET) ||
    ss.insertSheet(DASHBOARD_SHEET);
  sheet.setTabColor(CONFIG.colors.gold);
  sheet.setRightToLeft(true);
  try {
    sheet.getCharts().forEach(function (chart) { sheet.removeChart(chart); });
  } catch (e) { /* charts rebuilt below */ }
  sheet.clear();
  sheet.setFrozenRows(4);
  var tasks = SHEETS.tasks;
  function rng(def, key) {
    var col = colLetter_(colIndex_(def, key));
    return "'" + def.name + "'!" + col + '2:' + col + '2000';
  }
  var statusR = rng(tasks, 'status'), dueR = rng(tasks, 'due_date');
  var ownerR = rng(tasks, 'owner'), envR = rng(tasks, 'environment');
  var taskIdR = rng(tasks, 'id');
  var dueVal = 'IFERROR(DATEVALUE(' + dueR + '),' + dueR + ')';
  var overdueFormula = '=SUMPRODUCT(--(' + dueR + '<>""),--(' + dueVal +
    '<TODAY()),--(' + statusR + '<>"منجزة"),--(' + statusR + '<>"ملغاة"))';
  var todayFormula = '=SUMPRODUCT(--(' + dueR + '<>""),--(' + dueVal +
    '=TODAY()),--(' + statusR + '<>"منجزة"),--(' + statusR + '<>"ملغاة"))';

  sheet.getRange('A1:E1').merge().setValue(CONFIG.brand + ' — لوحة المؤشرات')
    .setFontSize(20).setFontWeight('bold')
    .setFontColor(CONFIG.colors.deepTeal);
  sheet.setRowHeight(1, 38);
  sheet.getRange('A2:E2').merge().setValue(CONFIG.tagline)
    .setFontColor(CONFIG.colors.teal).setFontSize(12);
  sheet.getRange('A3').setValue('آخر مزامنة:').setFontWeight('bold');
  sheet.getRange('C3').setValue('حالة المزامنة:').setFontWeight('bold');
  var props = PropertiesService.getScriptProperties();
  sheet.getRange('B3').setValue(props.getProperty('last_sync_at') || '—');
  sheet.getRange('D3').setValue(props.getProperty('last_sync_status') || '—');

  var kpis = [
    ['الاجتماعات', '=COUNTA(' + rng(SHEETS.meetings, 'id') + ')'],
    ['إجمالي المهام', '=COUNTA(' + taskIdR + ')'],
    ['القرارات', '=COUNTA(' + rng(SHEETS.decisions, 'id') + ')'],
    ['الأشخاص', '=COUNTA(' + rng(SHEETS.people, 'name') + ')'],
    ['منجزة', '=COUNTIF(' + statusR + ',"منجزة")'],
    ['قيد التنفيذ', '=COUNTIF(' + statusR + ',"قيد التنفيذ")'],
    ['جديدة', '=COUNTIF(' + statusR + ',"جديدة")'],
    ['متأخرة', overdueFormula],
    ['مستحقة اليوم', todayFormula],
    ['نسبة الإنجاز', '=IF(COUNTA(' + taskIdR + ')=0,0,COUNTIF(' + statusR +
      ',"منجزة")/COUNTA(' + taskIdR + '))']
  ];
  tableHeader_(sheet, 5, ['المؤشر', 'القيمة']);
  kpis.forEach(function (row, i) {
    var r = 6 + i;
    sheet.getRange(r, 1).setValue(row[0]);
    sheet.getRange(r, 2).setFormula(row[1]).setFontWeight('bold')
      .setFontSize(13).setFontColor(CONFIG.colors.deepTeal);
    sheet.setRowHeight(r, 22);
  });
  sheet.getRange(15, 2).setNumberFormat('0.0%');
  try {
    sheet.setConditionalFormatRules([
      SpreadsheetApp.newConditionalFormatRule()
        .whenFormulaSatisfied('$B$13>0').setBackground('#F8D7D7')
        .setRanges([sheet.getRange('A13:B13')]).build(),
      SpreadsheetApp.newConditionalFormatRule()
        .whenFormulaSatisfied('$B$14>0').setBackground('#FBEBC8')
        .setRanges([sheet.getRange('A14:B14')]).build()
    ]);
  } catch (e) { /* cosmetic */ }

  // Status table (pie chart source).
  var statusStart = 17;
  sheet.getRange(statusStart, 1).setValue('المهام حسب الحالة')
    .setFontWeight('bold').setFontSize(13)
    .setFontColor(CONFIG.colors.deepTeal);
  tableHeader_(sheet, statusStart + 1, ['الحالة', 'العدد']);
  TASK_STATUSES.forEach(function (status, i) {
    var r = statusStart + 2 + i;
    sheet.getRange(r, 1).setValue(status);
    sheet.getRange(r, 2).setFormula(
      '=COUNTIF(' + statusR + ',"' + status + '")');
  });

  // Environment table (bar chart source) with completion %.
  var envStart = statusStart + 2 + TASK_STATUSES.length + 1;
  sheet.getRange(envStart, 1).setValue('حسب البيئة').setFontWeight('bold')
    .setFontSize(13).setFontColor(CONFIG.colors.deepTeal);
  tableHeader_(sheet, envStart + 1,
               ['البيئة', 'الإجمالي', 'المنجز', 'المتأخر', 'نسبة الإنجاز']);
  ENVIRONMENTS.forEach(function (env, i) {
    var r = envStart + 2 + i;
    sheet.getRange(r, 1).setValue(env);
    sheet.getRange(r, 2).setFormula('=COUNTIF(' + envR + ',"' + env + '")');
    sheet.getRange(r, 3).setFormula('=COUNTIFS(' + envR + ',"' + env +
      '",' + statusR + ',"منجزة")');
    sheet.getRange(r, 4).setFormula(
      '=SUMPRODUCT(--(' + envR + '="' + env + '"),--(' + dueR + '<>""),' +
      '--(' + dueVal + '<TODAY()),--(' + statusR + '<>"منجزة"),--(' +
      statusR + '<>"ملغاة"))');
    sheet.getRange(r, 5).setFormula(
      '=IF(B' + r + '=0,0,C' + r + '/B' + r + ')')
      .setNumberFormat('0.0%');
  });

  // Workload table (bar chart source) with completion %.
  var personStart = envStart + 2 + ENVIRONMENTS.length + 1;
  sheet.getRange(personStart, 1).setValue('حسب المسؤول (عبء العمل)')
    .setFontWeight('bold').setFontSize(13)
    .setFontColor(CONFIG.colors.deepTeal);
  tableHeader_(sheet, personStart + 1,
               ['المسؤول', 'الإجمالي', 'المنجز', 'المتأخر', 'نسبة الإنجاز']);
  for (var i = 0; i < 30; i++) {
    var r2 = personStart + 2 + i;
    var nameCell = "'" + SHEETS.people.name + "'!A" + (i + 2);
    sheet.getRange(r2, 1).setFormula(
      '=IF(' + nameCell + '="","",' + nameCell + ')');
    sheet.getRange(r2, 2).setFormula('=IF(A' + r2 + '="","",COUNTIF(' +
      ownerR + ',A' + r2 + '))');
    sheet.getRange(r2, 3).setFormula('=IF(A' + r2 + '="","",COUNTIFS(' +
      ownerR + ',A' + r2 + ',' + statusR + ',"منجزة"))');
    sheet.getRange(r2, 4).setFormula('=IF(A' + r2 + '="","",SUMPRODUCT(' +
      '--(' + ownerR + '=A' + r2 + '),--(' + dueR + '<>""),--(' + dueVal +
      '<TODAY()),--(' + statusR + '<>"منجزة"),--(' + statusR +
      '<>"ملغاة")))');
    sheet.getRange(r2, 5).setFormula(
      '=IF(OR(A' + r2 + '="",B' + r2 + '=0),0,C' + r2 + '/B' + r2 + ')')
      .setNumberFormat('0.0%');
  }

  sheet.setColumnWidth(1, 240);
  [2, 3, 4, 5].forEach(function (c) { sheet.setColumnWidth(c, 120); });
  sheet.setColumnWidth(6, 40);

  // Native charts (rebuilt each setup; data ranges above).
  try {
    var pie = sheet.newChart().setChartType(Charts.ChartType.PIE)
      .addRange(sheet.getRange(statusStart + 1, 1,
                              TASK_STATUSES.length + 1, 2))
      .setPosition(5, 7, 0, 0)
      .setOption('title', 'المهام حسب الحالة')
      .setOption('colors', ['#14919B', '#E9B44C', '#0B3B39', '#C0392B',
                            '#999999'])
      .setOption('width', 520).setOption('height', 320).build();
    sheet.insertChart(pie);
    var envBar = sheet.newChart().setChartType(Charts.ChartType.COLUMN)
      .addRange(sheet.getRange(envStart + 1, 1, ENVIRONMENTS.length + 1, 3))
      .setPosition(22, 7, 0, 0)
      .setOption('title', 'المهام حسب البيئة (الإجمالي/المنجز)')
      .setOption('colors', ['#0B3B39', '#14919B'])
      .setOption('width', 520).setOption('height', 320).build();
    sheet.insertChart(envBar);
    var loadBar = sheet.newChart().setChartType(Charts.ChartType.BAR)
      .addRange(sheet.getRange(personStart + 1, 1, 11, 3))
      .setPosition(39, 7, 0, 0)
      .setOption('title', 'عبء العمل حسب المسؤول (أول 10)')
      .setOption('colors', ['#0B3B39', '#E9B44C'])
      .setOption('width', 520).setOption('height', 360).build();
    sheet.insertChart(loadBar);
  } catch (e) { /* charts are best-effort; tables carry the numbers */ }

  protectWarningOnly_(sheet, sheet.getRange(5, 1, personStart + 32, 5),
                      'مُنجِز: صيغ لوحة المؤشرات');
  applyPrintSetup_(sheet);
}

function tableHeader_(sheet, row, headers) {
  headers.forEach(function (h, i) {
    sheet.getRange(row, i + 1).setValue(h).setFontWeight('bold')
      .setBackground(CONFIG.colors.teal).setFontColor('#FFFFFF')
      .setHorizontalAlignment('center');
  });
  sheet.setRowHeight(row, 26);
}

function setupGuide_() {
  var ss = spreadsheet_();
  var sheet = ss.getSheetByName(GUIDE_SHEET) || ss.insertSheet(GUIDE_SHEET);
  sheet.setTabColor(CONFIG.colors.ink);
  sheet.setRightToLeft(true);
  sheet.clear();
  sheet.setFrozenRows(1);
  sheet.getRange('A1').setValue(CONFIG.brand + ' — القوائم والدليل')
    .setFontSize(18).setFontWeight('bold')
    .setFontColor(CONFIG.colors.deepTeal);
  var sections = [
    ['طريقة الاستخدام',
     '1) شغّل setupWorkbook مرة واحدة (آمن تكراره؛ لا يحذف بيانات).\n' +
     '2) انشر Web App وضع الرابط في APPS_SCRIPT_WEBHOOK_URL بالخادم.\n' +
     '3) الاجتماعات تُحلَّل في مُنجِز وتُعتمد بشريًا قبل إنشاء المهام.\n' +
     '4) لوحة_المؤشرات صيغ حية؛ عمود جودة_البيانات ينبّه للمكرر/الناقص.'],
    ['الأدوار',
     'إدارة: كل شيء + سجل التدقيق والمزامنة. عضو: إنشاء واعتماد وتحديث. ' +
     'مراقب: اطلاع فقط. الدعوات في ورقة الدعوات تُقبل عند أول دخول ' +
     'بنفس البريد.'],
    ['الخصوصية',
     'تُخزن أسماء وبريد الأشخاص لغرض رموز الدخول والتذكيرات فقط. ' +
     'أرقام الهوية/الجواز مرفوضة برمجيًا. رموز الدخول تُخزن مجزّأة ' +
     '(SHA-256) بصلاحية 10 دقائق. استيراد التقويم يجلب العنوان والوقت ' +
     'وعدد الحضور فقط دون الوصف.'],
    ['المزامنة',
     'الخادم يكتب عبر الويب هوك (توكن SYNC_TOKEN). آخر مزامنة وحالتها ' +
     'في أعلى لوحة_المؤشرات. جهات_الاتصال مرآة من الأشخاص. ' +
     'لا تحرّر أعمدة الصيغ (جودة_البيانات/رابط_أول_مرفق) يدويًا.']
  ];
  var row = 3;
  sections.forEach(function (section) {
    sheet.getRange(row, 1).setValue(section[0]).setFontWeight('bold')
      .setFontSize(13).setFontColor(CONFIG.colors.deepTeal);
    sheet.getRange(row + 1, 1).setValue(section[1]).setWrap(true)
      .setVerticalAlignment('top');
    sheet.setRowHeight(row + 1, 72);
    row += 3;
  });
  var lists = [
    ['حالات المهام', TASK_STATUSES], ['الأولويات', PRIORITIES],
    ['البيئات', ENVIRONMENTS], ['الأدوار', ROLES_AR],
    ['حالات الاجتماعات', MEETING_STATUSES],
    ['حالات القرارات', DECISION_STATUSES], ['التكرار', RECURRENCES],
    ['المصادر', TASK_SOURCES], ['حالات الدعوات', INVITE_STATUSES]
  ];
  sheet.getRange(row, 1).setValue('القوائم المرجعية (قيم القوائم المنسدلة)')
    .setFontWeight('bold').setFontSize(13)
    .setFontColor(CONFIG.colors.deepTeal);
  row++;
  lists.forEach(function (list, i) {
    var col = i + 1;
    sheet.getRange(row, col).setValue(list[0]).setFontWeight('bold')
      .setBackground(CONFIG.colors.teal).setFontColor('#FFFFFF')
      .setWrap(true);
    list[1].forEach(function (value, j) {
      sheet.getRange(row + 1 + j, col).setValue(value);
    });
    sheet.setColumnWidth(col, 130);
  });
  sheet.setColumnWidth(1, 520);
  protectWarningOnly_(sheet, sheet.getRange(1, 1, row + 8, lists.length),
                      'مُنجِز: الدليل والقوائم');
  applyPrintSetup_(sheet);
}

function setupNamedRanges_() {
  var ss = spreadsheet_();
  var defs = [
    ['مهام_الحالة', SHEETS.tasks, 'status'],
    ['مهام_الموعد', SHEETS.tasks, 'due_date'],
    ['مهام_المسؤول', SHEETS.tasks, 'owner'],
    ['مهام_البيئة', SHEETS.tasks, 'environment'],
    ['اجتماعات_الحالة', SHEETS.meetings, 'status'],
    ['أشخاص_البريد', SHEETS.people, 'email']
  ];
  try {
    var wanted = {};
    defs.forEach(function (d) { wanted[d[0]] = true; });
    wanted['آخر_مزامنة'] = true;
    ss.getNamedRanges().forEach(function (named) {
      if (wanted[named.getName()]) named.remove();
    });
    defs.forEach(function (d) {
      var sheet = getOrCreateSheet_(d[1]);
      var col = colIndex_(d[1], d[2]) + 1;
      ss.setNamedRange(d[0], sheet.getRange(2, col, 1999, 1));
    });
    var dashboard = ss.getSheetByName(DASHBOARD_SHEET);
    if (dashboard) ss.setNamedRange('آخر_مزامنة', dashboard.getRange('B3'));
  } catch (e) { /* named ranges are convenience only */ }
}

/** Contacts sheet = live mirror of people (role/email/environment). */
function syncContacts_() {
  var def = SHEETS.contacts;
  var sheet = getOrCreateSheet_(def);
  ensureHeaders_(sheet, def);
  var people = readRecords_(SHEETS.people);
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    sheet.getRange(2, 1, lastRow - 1, def.fields.length).clearContent();
  }
  if (!people.length) return { synced: 0 };
  var rows = people.map(function (person) {
    return recordToRow_(def, {
      name: person.name, email: person.email, role: person.role,
      environment: person.environment, sync_note: CONTACTS_SYNC_NOTE
    });
  });
  sheet.getRange(2, 1, rows.length, def.fields.length).setValues(rows);
  return { synced: rows.length };
}

function syncContactsNow() {
  var result = syncContacts_();
  SpreadsheetApp.getUi().alert('حُدّثت جهات الاتصال: ' + result.synced);
}

/** Record last sync time/status on the dashboard + script properties. */
function updateSyncStatus_(action, ok) {
  try {
    var stamp = Utilities.formatDate(new Date(),
      Session.getScriptTimeZone(), 'yyyy-MM-dd HH:mm:ss');
    var status = (ok ? 'ناجحة' : 'فاشلة') + ' (' + action + ')';
    var props = PropertiesService.getScriptProperties();
    props.setProperty('last_sync_at', stamp);
    props.setProperty('last_sync_status', status);
    var dashboard = spreadsheet_().getSheetByName(DASHBOARD_SHEET);
    if (dashboard) {
      dashboard.getRange('B3').setValue(stamp);
      dashboard.getRange('D3').setValue(status);
    }
  } catch (e) { /* sync status must never fail the action */ }
}

function onOpen() {
  SpreadsheetApp.getUi().createMenu('مُنجِز')
    .addItem('إعداد المصنف (آمن التكرار)', 'setupWorkbook')
    .addItem('تحديث جهات الاتصال', 'syncContactsNow')
    .addItem('تثبيت التذكير الأسبوعي (الأحد 8 صباحًا)', 'installWeeklyTrigger')
    .addItem('إرسال التقرير الأسبوعي الآن', 'weeklyEmailNow')
    .addToUi();
}

// ------------------------------------------------------------------- webhook

function doGet() {
  return jsonOut_({ ok: true, service: 'munjiz', name_ar: CONFIG.brand });
}

function doPost(e) {
  var body = {};
  try {
    body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
  } catch (err) {
    return jsonOut_({ ok: false, error: 'invalid_json',
                      message_ar: 'طلب غير صالح.' });
  }
  var action = String(body.action || '');
  if (action === 'health') {
    return jsonOut_({ ok: true, service: 'munjiz', name_ar: CONFIG.brand });
  }
  var expected = scriptProp_('SYNC_TOKEN');
  if (!expected || String(body.token || '') !== expected) {
    return jsonOut_({ ok: false, error: 'unauthorized',
                      message_ar: 'توكن المزامنة غير صحيح.' });
  }
  try {
    var result = dispatchAction_(action, body);
    if (action.indexOf('get_') !== 0 && action.indexOf('verify_') !== 0 &&
        action.indexOf('send_login') !== 0) {
      updateSyncStatus_(action, true);
    }
    return result;
  } catch (err) {
    updateSyncStatus_(action, false);
    return jsonOut_({ ok: false, error: String(err && err.message || err),
                      message_ar: 'فشل تنفيذ الإجراء في جدول البيانات.' });
  }
}

function dispatchAction_(action, body) {
    switch (action) {
      case 'send_login_code': return jsonOut_(sendLoginCode_(body));
      case 'verify_login_code': return jsonOut_(verifyLoginCode_(body));
      case 'upsert_meetings':
        return jsonOut_(okCount_(upsertRecords_(SHEETS.meetings, body.meetings)));
      case 'get_meetings':
        return jsonOut_({ ok: true, meetings: readRecords_(SHEETS.meetings) });
      case 'upsert_tasks':
        return jsonOut_(okCount_(upsertRecords_(SHEETS.tasks, body.tasks)));
      case 'get_tasks':
        return jsonOut_({ ok: true, tasks: readRecords_(SHEETS.tasks) });
      case 'delete_task': return jsonOut_(deleteTask_(body));
      case 'upsert_people': {
        var peopleResult = upsertRecords_(SHEETS.people, body.people);
        syncContacts_();
        return jsonOut_(okCount_(peopleResult));
      }
      case 'get_people':
        return jsonOut_({ ok: true, people: readRecords_(SHEETS.people) });
      case 'upsert_decisions':
        return jsonOut_(okCount_(upsertRecords_(SHEETS.decisions, body.decisions)));
      case 'get_decisions':
        return jsonOut_({ ok: true, decisions: readRecords_(SHEETS.decisions) });
      case 'append_audit': return jsonOut_(appendAudit_(body.entry || {}));
      case 'get_audit': return jsonOut_(getAudit_(body.limit));
      case 'upsert_invites':
        return jsonOut_(okCount_(upsertRecords_(SHEETS.invites, body.invites)));
      case 'get_invites':
        return jsonOut_({ ok: true, invites: readRecords_(SHEETS.invites) });
      case 'upsert_contacts': return jsonOut_(upsertContacts_(body));
      case 'get_contacts':
        return jsonOut_({ ok: true, contacts: readRecords_(SHEETS.contacts) });
      case 'append_webhook_log':
        return jsonOut_(appendWebhookLog_(body.entry || {}));
      case 'get_webhook_log': return jsonOut_(getWebhookLog_(body.limit));
      case 'get_calendar_events':
        return jsonOut_(getCalendarEvents_(body));
      case 'send_reminders': return jsonOut_(sendReminders_(body));
      case 'create_calendar_events': return jsonOut_(createCalendarEvents_(body));
      case 'weekly_email': return jsonOut_(weeklyEmail_(body));
      default:
        return jsonOut_({ ok: false, error: 'unknown_action',
                          message_ar: 'إجراء غير معروف.' });
    }
}

function okCount_(result) {
  return { ok: true, inserted: result.inserted, updated: result.updated };
}

function deleteTask_(body) {
  var def = SHEETS.tasks;
  var sheet = getOrCreateSheet_(def);
  var idCol = colIndex_(def, 'id') + 1;
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    var ids = sheet.getRange(2, idCol, lastRow - 1, 1).getValues();
    for (var i = 0; i < ids.length; i++) {
      if (String(ids[i][0]) === String(body.task_id || '')) {
        sheet.deleteRow(i + 2);
        return { ok: true, deleted: true };
      }
    }
  }
  return { ok: true, deleted: false };
}

function appendAudit_(entry) {
  var def = SHEETS.audit;
  var sheet = getOrCreateSheet_(def);
  ensureHeaders_(sheet, def);
  sheet.appendRow(recordToRow_(def, {
    time: entry.time || new Date().toISOString(),
    actor: entry.actor || 'النظام', role: entry.role || '',
    action: entry.action || '', target: entry.target || '',
    details: entry.details || ''
  }));
  return { ok: true };
}

function getAudit_(limit) {
  var records = readRecords_(SHEETS.audit);
  var n = Math.max(1, Math.min(Number(limit) || 200, 1000));
  return { ok: true, entries: records.slice(-n).reverse() };
}

// ---------------------------------------------------------------- login code

function findPersonByEmail_(email) {
  var people = readRecords_(SHEETS.people);
  for (var i = 0; i < people.length; i++) {
    if (String(people[i].email || '').trim().toLowerCase() === email) {
      return people[i];
    }
  }
  return null;
}

function hashCode_(email, code) {
  var bytes = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256,
    email + ':' + code + ':' + scriptProp_('SYNC_TOKEN'),
    Utilities.Charset.UTF_8);
  return bytes.map(function (b) {
    return ('0' + (b & 0xff).toString(16)).slice(-2);
  }).join('');
}

function sendLoginCode_(body) {
  var email = String(body.email || '').trim().toLowerCase();
  var generic = { ok: true, sent: true,
    message_ar: 'إذا كان بريدك مسجلًا فسيصلك رمز تحقق من 6 أرقام.' };
  if (!email) return generic;
  var person = findPersonByEmail_(email);
  var eligible = !!person || body.is_admin === true ||
    adminEmails_().indexOf(email) >= 0;
  if (!eligible) return generic; // no account enumeration
  var props = PropertiesService.getScriptProperties();
  var key = 'login_' + email;
  var now = Math.floor(Date.now() / 1000);
  var previous = props.getProperty(key);
  if (previous) {
    try {
      var parsed = JSON.parse(previous);
      if (now - (parsed.lastSent || 0) < CONFIG.loginCodeResendCooldownSeconds) {
        return generic;
      }
    } catch (e) { /* overwrite below */ }
  }
  var code = String(Math.floor(100000 + Math.random() * 900000));
  props.setProperty(key, JSON.stringify({
    hash: hashCode_(email, code),
    exp: now + CONFIG.loginCodeTtlSeconds,
    attempts: 0, lastSent: now
  }));
  var name = person ? person.name : '';
  MailApp.sendEmail({
    to: email,
    subject: CONFIG.brand + ' — رمز تسجيل الدخول',
    body: 'مرحبًا ' + name + '،\n\nرمز تسجيل الدخول إلى ' + CONFIG.brand +
      ' هو: ' + code + '\nالرمز صالح لمدة 10 دقائق. لا تشاركه مع أحد.\n\n' +
      CONFIG.tagline,
    htmlBody: emailHtml_('رمز تسجيل الدخول',
      '<p>مرحبًا ' + escapeHtml_(name) + '،</p>' +
      '<p>رمز تسجيل الدخول إلى <b>' + CONFIG.brand + '</b> هو:</p>' +
      '<p style="font-size:28px;font-weight:bold;letter-spacing:4px;color:' +
      CONFIG.colors.deepTeal + '">' + code + '</p>' +
      '<p>الرمز صالح لمدة 10 دقائق. لا تشاركه مع أحد.</p>')
  });
  return generic;
}

function verifyLoginCode_(body) {
  var email = String(body.email || '').trim().toLowerCase();
  var code = String(body.code || '').trim();
  var invalid = { ok: true, valid: false,
    message_ar: 'رمز التحقق غير صحيح أو منتهي الصلاحية.' };
  var props = PropertiesService.getScriptProperties();
  var key = 'login_' + email;
  var raw = props.getProperty(key);
  if (!raw) return invalid;
  var record;
  try { record = JSON.parse(raw); } catch (e) { return invalid; }
  var now = Math.floor(Date.now() / 1000);
  if (now > record.exp || record.attempts >= CONFIG.loginCodeMaxAttempts) {
    props.deleteProperty(key);
    return invalid;
  }
  if (hashCode_(email, code) !== record.hash) {
    record.attempts++;
    props.setProperty(key, JSON.stringify(record));
    return invalid;
  }
  props.deleteProperty(key);
  var person = findPersonByEmail_(email) || {};
  return { ok: true, valid: true, person: {
    name: person.name || '', email: email,
    role: person.role || (body.is_admin ? 'إدارة' : 'مراقب'),
    environment: person.environment || ''
  } };
}

// ------------------------------------------------------- reminders / calendar

function peopleByName_(extraPeople) {
  var map = {};
  readRecords_(SHEETS.people).concat(extraPeople || []).forEach(function (p) {
    if (p && p.name) map[String(p.name).trim()] = p;
  });
  return map;
}

function taskLinesHtml_(tasks) {
  return '<ul>' + tasks.map(function (t) {
    return '<li><b>' + escapeHtml_(t.title) + '</b> — الموعد: ' +
      escapeHtml_(t.due_date || '—') + '، الأولوية: ' +
      escapeHtml_(t.priority || 'متوسطة') + '، الحالة: ' +
      escapeHtml_(t.status || 'جديدة') + ' (' + escapeHtml_(t.id || '') + ')</li>';
  }).join('') + '</ul>';
}

function sendReminders_(body) {
  var tasks = body.tasks || [];
  var byName = peopleByName_(body.people);
  var kind = body.kind === 'assignment' ? 'assignment' : 'reminder';
  var subject = kind === 'assignment'
    ? CONFIG.brand + ' — مهام جديدة مسندة إليك'
    : CONFIG.brand + ' — تذكير بمهام مستحقة';
  if (body.test_mode) {
    var testEmails = (body.test_emails || []).filter(function (e) { return e; });
    if (!testEmails.length) {
      return { ok: true, sent: 0, message_ar: 'وضع الاختبار دون بريد اختبار.' };
    }
    MailApp.sendEmail({
      to: testEmails.join(','),
      subject: '[اختبار] ' + subject,
      body: 'مهام مستحقة قريبًا أو متأخرة: ' + tasks.length,
      htmlBody: emailHtml_('تذكير تجريبي — ' + CONFIG.brand,
        '<p>هذه رسالة اختبار. المهام المستحقة قريبًا أو المتأخرة:</p>' +
        taskLinesHtml_(tasks))
    });
    return { ok: true, sent: testEmails.length, test_mode: true,
             message_ar: 'أُرسل تذكير الاختبار.' };
  }
  var grouped = {};
  tasks.forEach(function (task) {
    var email = String(task.owner_email || '').trim().toLowerCase();
    if (!email && byName[String(task.owner || '').trim()]) {
      email = String(byName[String(task.owner).trim()].email || '')
        .trim().toLowerCase();
    }
    if (!email) return;
    grouped[email] = grouped[email] || [];
    grouped[email].push(task);
  });
  var sent = 0;
  Object.keys(grouped).forEach(function (email) {
    var mine = grouped[email];
    MailApp.sendEmail({
      to: email, subject: subject,
      body: mine.map(function (t) {
        return '- ' + t.title + ' (الموعد: ' + (t.due_date || '—') + ')';
      }).join('\n'),
      htmlBody: emailHtml_(subject,
        '<p>لديك ' + mine.length + ' مهمة تحتاج متابعة:</p>' +
        taskLinesHtml_(mine) +
        '<p>حدّث حالة كل مهمة في ' + CONFIG.brand + ' حتى الإغلاق.</p>')
    });
    sent++;
  });
  return { ok: true, sent: sent, tasks: tasks.length,
           message_ar: 'أُرسلت التذكيرات إلى ' + sent + ' مسؤول.' };
}

function createCalendarEvents_(body) {
  var tasks = body.tasks || [];
  var byName = peopleByName_(body.people);
  var calendar = CalendarApp.getDefaultCalendar();
  var created = 0, events = [];
  tasks.forEach(function (task) {
    var due = String(task.due_date || '');
    var m = due.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return;
    var start = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 9, 0, 0);
    var end = new Date(start.getTime() + 60 * 60 * 1000);
    var title = '[' + (task.id || CONFIG.brand) + '] ' + task.title;
    var dayStart = new Date(start.getFullYear(), start.getMonth(), start.getDate());
    var dayEnd = new Date(dayStart.getTime() + 24 * 60 * 60 * 1000);
    var existing = calendar.getEvents(dayStart, dayEnd).some(function (ev) {
      return ev.getTitle() === title;
    });
    if (existing) return;
    var email = String(task.owner_email || '').trim();
    if (!email && byName[String(task.owner || '').trim()]) {
      email = String(byName[String(task.owner).trim()].email || '').trim();
    }
    var options = {
      description: CONFIG.brand + ' — مهمة مسندة إلى ' + (task.owner || '—') +
        '\nالأولوية: ' + (task.priority || 'متوسطة') +
        '\nالبيئة: ' + (task.environment || '—')
    };
    if (email) options.guests = email;
    var event = calendar.createEvent(title, start, end, options);
    created++;
    events.push({ task_id: task.id || '', event_id: event.getId() });
  });
  return { ok: true, created: created, events: events };
}


// ------------------------------------------- v2: calendar / invites / log

/** Next N days (default 14, cap 31) from the default calendar.
 *  Privacy: title/start/end/attendees COUNT only — never description,
 *  location, or attendee emails. */
function getCalendarEvents_(body) {
  var days = Math.max(1, Math.min(Number(body && body.days) || 14, 31));
  var now = new Date();
  var until = new Date(now.getTime() + days * 24 * 60 * 60 * 1000);
  var events = CalendarApp.getDefaultCalendar().getEvents(now, until);
  return { ok: true, days: days, events: events.map(function (event) {
    var guests = [];
    try { guests = event.getGuestList() || []; } catch (e) { guests = []; }
    return {
      id: event.getId(),
      title: event.getTitle() || 'اجتماع',
      start: event.getStartTime().toISOString(),
      end: event.getEndTime().toISOString(),
      attendees_count: guests.length,
      all_day: event.isAllDayEvent()
    };
  }) };
}

function upsertContacts_(body) {
  // Contacts mirror people: write through to people, then re-mirror.
  var result = upsertRecords_(SHEETS.people, body.contacts || []);
  syncContacts_();
  return okCount_(result);
}

function appendWebhookLog_(entry) {
  var def = SHEETS.webhook_log;
  var sheet = getOrCreateSheet_(def);
  ensureHeaders_(sheet, def);
  sheet.appendRow(recordToRow_(def, {
    time: entry.time || new Date().toISOString(),
    event: entry.event || '', task_id: entry.task_id || '',
    test_mode: !!entry.test_mode, delivered: !!entry.delivered,
    status_code: entry.status_code == null ? '' : entry.status_code,
    error: entry.error || ''
  }));
  return { ok: true };
}

function getWebhookLog_(limit) {
  var records = readRecords_(SHEETS.webhook_log);
  var n = Math.max(1, Math.min(Number(limit) || 100, 500));
  return { ok: true, entries: records.slice(-n).reverse() };
}

// ------------------------------------------------------------- weekly email

function weeklyEmail_(body) {
  var recipients = (body && body.emails) || adminEmails_();
  recipients = recipients.filter(function (e) { return e; });
  if (!recipients.length) {
    return { ok: true, sent: 0,
             message_ar: 'لا مستلمين: عيّن ADMIN_EMAILS في خصائص السكربت.' };
  }
  var tasks = readRecords_(SHEETS.tasks)
    .filter(function (t) { return t.status !== 'ملغاة'; });
  var today = Utilities.formatDate(new Date(), Session.getScriptTimeZone(),
                                   'yyyy-MM-dd');
  var done = tasks.filter(function (t) { return t.status === 'منجزة'; });
  var overdue = tasks.filter(function (t) {
    return t.status !== 'منجزة' && t.due_date && t.due_date < today;
  });
  var decisions = readRecords_(SHEETS.decisions).slice(-5).reverse();
  var rate = tasks.length ? Math.round(1000 * done.length / tasks.length) / 10 : 0;
  var html = '<p>ملخص الأسبوع من <b>' + CONFIG.brand + '</b>:</p><ul>' +
    '<li>إجمالي المهام: ' + tasks.length + '</li>' +
    '<li>منجزة: ' + done.length + ' (' + rate + '%)</li>' +
    '<li>متأخرة: ' + overdue.length + '</li></ul>' +
    (overdue.length ? '<p><b>المهام المتأخرة:</b></p>' + taskLinesHtml_(overdue) : '') +
    (decisions.length ? '<p><b>قرارات حديثة:</b></p><ul>' + decisions.map(
      function (d) { return '<li>' + escapeHtml_(d.text) + '</li>'; }
    ).join('') + '</ul>' : '');
  MailApp.sendEmail({
    to: recipients.join(','),
    subject: CONFIG.brand + ' — التقرير الأسبوعي التنفيذي',
    body: 'إجمالي المهام: ' + tasks.length + '، منجزة: ' + done.length +
      ' (' + rate + '%)، متأخرة: ' + overdue.length,
    htmlBody: emailHtml_('التقرير الأسبوعي التنفيذي', html)
  });
  return { ok: true, sent: recipients.length,
           message_ar: 'أُرسل التقرير الأسبوعي.' };
}

function weeklyEmailNow() {
  var result = weeklyEmail_({});
  SpreadsheetApp.getUi().alert(result.message_ar || 'تم.');
}

/** Sunday 08:00: reminders for due/overdue tasks + weekly email to admins. */
function weeklyJob_() {
  var today = Utilities.formatDate(new Date(), Session.getScriptTimeZone(),
                                   'yyyy-MM-dd');
  var horizonDate = new Date(Date.now() + 3 * 24 * 60 * 60 * 1000);
  var horizon = Utilities.formatDate(horizonDate, Session.getScriptTimeZone(),
                                     'yyyy-MM-dd');
  var due = readRecords_(SHEETS.tasks).filter(function (t) {
    return t.status !== 'منجزة' && t.status !== 'ملغاة' &&
      t.due_date && t.due_date <= horizon && today <= horizon;
  });
  sendReminders_({ tasks: due, kind: 'reminder' });
  weeklyEmail_({});
}

function installWeeklyTrigger() {
  ScriptApp.getProjectTriggers().forEach(function (trigger) {
    if (trigger.getHandlerFunction() === 'weeklyJob_') {
      ScriptApp.deleteTrigger(trigger);
    }
  });
  ScriptApp.newTrigger('weeklyJob_').timeBased()
    .onWeekDay(ScriptApp.WeekDay.SUNDAY).atHour(8).create();
  return 'ثُبّت المشغّل الأسبوعي: الأحد 8 صباحًا (تذكيرات + تقرير أسبوعي).';
}

// -------------------------------------------------------------------- email

function escapeHtml_(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function emailHtml_(title, innerHtml) {
  return '<div dir="rtl" style="font-family:Tahoma,Arial,sans-serif;' +
    'color:' + CONFIG.colors.ink + ';max-width:640px;margin:auto">' +
    '<div style="background:' + CONFIG.colors.deepTeal + ';color:#fff;' +
    'padding:18px 22px;border-bottom:4px solid ' + CONFIG.colors.gold + '">' +
    '<div style="font-size:24px;font-weight:bold">' + CONFIG.brand + '</div>' +
    '<div style="color:#CFE8E6;font-size:13px">' + CONFIG.tagline + '</div></div>' +
    '<div style="padding:20px 22px"><h2 style="color:' +
    CONFIG.colors.deepTeal + ';margin-top:0">' + escapeHtml_(title) + '</h2>' +
    innerHtml + '</div></div>';
}
