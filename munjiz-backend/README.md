# مُنجِز — Backend + Integration

مساعد العمليات الإدارية بالذكاء الاصطناعي: يحوّل نص الاجتماع إلى ملخص وقرارات
ومهام بمسؤولين ومواعيد، بمراجعة بشرية إلزامية قبل الاعتماد، ثم متابعة وتذكير
وتقرير أسبوعي. الهوية: deep teal `#0B3B39`، teal `#14919B`، gold `#E9B44C`،
ink `#10201F`، خطا Tajawal + Cairo.

## البنية

```
backend/
  app/
    main.py         FastAPI app factory + كل المسارات (/api/v1)
    config.py       الإعدادات من البيئة + الهوية
    auth.py         رمز دخول بريدي + توكن HMAC (admin/member/viewer)
    security.py     بوابة APP_API_KEY + حد معدل + حد حجم + ترويسات أمان
    store.py        مخزن ذاكرة + كتابة فورية للشيت + سجل تدقيق
    webhook.py      عميل Apps Script webhook
    extractor.py    Gemini JSON صارم + مستخرج عربي حتمي بديل
    seed_data.py    3 سيناريوهات: تعليم (ريهام) / مبيعات (محمد) / حكومي (حمد)
    pdf_reports.py  محضر اجتماع + تقرير أسبوعي PDF عربي RTL + شعار PIL
    assets/fonts/   IBM Plex Sans Arabic (احتياطي؛ Tajawal/Cairo وقت بناء Docker)
  tests/test_munjiz.py
  Dockerfile / requirements.txt / render.yaml / .env.example
integration/
  Code.gs           Apps Script: شيت + webhook + بريد + تقويم + مشغّل أسبوعي
```

## التشغيل المحلي (وضع تجريبي — دون أي مفاتيح)

```bash
cd backend
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --reload --port 8000
# http://localhost:8000/api/v1/health  -> auth_enabled:false, demo_mode:true
# http://localhost:8000/docs
```

دون `APP_SECRET` يعمل النظام في **الوضع التجريبي**: تسجيل الدخول معطّل، كل
المسارات مفتوحة كمستخدم إدارة تجريبي، والبيانات تُبذر تلقائيًا بالسيناريوهات
الثلاثة (18 مهمة: متأخرة/اليوم/قيد التنفيذ/منجزة). `POST /api/v1/seed/demo`
يعيد تحميلها. الاختبارات: `python -m unittest discover -s tests -v`
(تعمل أيضًا تحت pytest).

## متغيرات البيئة

| المتغير | الافتراضي | الوصف |
|---|---|---|
| `APP_ENV` | `development` | `production` يعطّل `/docs` ويقيّد CORS ويضيف HSTS |
| `APP_SECRET` | فارغ | مفتاح توقيع التوكن؛ فارغ = وضع تجريبي مفتوح |
| `APP_API_KEY` | فارغ | إن عُيّن: الكتابات تتطلب `X-API-Key` أو Bearer |
| `ADMIN_EMAILS` | فارغ | بريدات إدارة دائمًا (تفوق شيت الأشخاص)، مفصولة بفواصل |
| `GEMINI_API_KEY` | فارغ | فارغ = المستخرج الحتمي البديل |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | نماذج 2.x تُستبدل تلقائيًا |
| `APPS_SCRIPT_WEBHOOK_URL` | فارغ | رابط `/exec` لتطبيق Apps Script |
| `SYNC_TOKEN` | فارغ | سر مشترك مع Code.gs (`APPS_SCRIPT_SYNC_TOKEN` مقبول كاسم بديل) |
| `SEED_DEMO` | `true` | بذر السيناريوهات عند فراغ المخزن |
| `CORS_ORIGINS` | فارغ | أصول إضافية (الافتراضي: `*.pages.dev` + localhost) |
| `RATE_LIMIT_PER_MINUTE` / `MAX_BODY_BYTES` | 120 / 4MB | حدود الحماية |
| `LOGIN_CODE_DEV_MODE` | `false` | محلي فقط: رمز الدخول في الاستجابة (`dev_code`) دون بريد |
| `NOTION_TOKEN` / `NOTION_DATABASE_ID` | فارغ | دفع Notion؛ فارغ = وضع اختبار (تسجيل فقط، لا يُسرّب التوكن أبدًا) |
| `OUTBOUND_WEBHOOK_URL` | فارغ | Make/n8n لأحداث `task.created/overdue/completed`؛ فارغ = وضع اختبار |
| `OUTBOUND_WEBHOOK_SECRET` | فارغ | اختياري: ترويسة `X-Munjiz-Secret` مع الويب هوك الصادر |

## واجهة API (الأساس `/api/v1` — الأخطاء تحمل `message_ar`)

| المسار | الوصف |
|---|---|
| `GET /health` | الحالة + `auth_enabled` + عدّادات + حالة المزامنة |
| `POST /auth/request-code` `{email}` | إرسال رمز 6 أرقام (رد عام دون كشف الحسابات) |
| `POST /auth/verify-code` `{email,code}` | `{token, user:{email,name,role,role_ar,environment}}` |
| `GET /dashboard` | `kpis{today,overdue,in_progress,done,total,completion_rate}` + `by_status` (حالة فعلية: المتأخرة منفصلة) + `by_person` + `by_environment` + `upcoming` + `overdue_tasks` |
| `GET/POST /meetings`، `GET /meetings/{id}` | اجتماعات (الحالة: مسودة/معتمد، المعرّف `MTG-XXXX`) |
| `POST /meetings/{id}/analyze` | `{summary,decisions,tasks[{title,owner,due_date,priority,environment,needs_completion}],risks,ai_used,model}` |
| `POST /meetings/{id}/approve` | اعتماد بشري: إنشاء مهام/قرارات + مزامنة + تقويم وتذكير (best-effort) |
| `GET /meetings/{id}/minutes.pdf` | محضر PDF (رقم `MNJ-YYYYMMDD-####`) |
| `GET /tasks?status=&owner=&environment=&q=` | فلترة (الحالة تقبل العربية/الإنجليزية) |
| `POST /tasks`، `PATCH /tasks/{id}`، `DELETE /tasks/{id}` (إدارة) | مهام `TSK-XXXX` |
| `GET/POST /people` | أشخاص مع عدّادات مهامهم |
| `GET /reports/weekly`، `GET /reports/weekly.pdf` | تقرير أسبوعي تنفيذي |
| `POST /reminders/send` `{test_mode,test_emails}` | تذكير عبر MailApp |
| `GET /audit` (إدارة)، `POST /sync` (إدارة)، `POST /seed/demo` (إدارة) | تدقيق/مزامنة/بذر |

### موجة 2 (wave 2 — إضافية، لا تكسر العقود)

| المسار | الوصف |
|---|---|
| `POST /ingest/email` `{raw_text}` أو `{eml_base64}` | تحليل بريد/`.eml` ← مسودات مهام/قرارات `source=بريد` (لا إنشاء قبل الاعتماد) |
| `POST /ingest/email/approve` `{draft_id}` أو `{tasks,decisions}` | اعتماد المسودات وإنشاء المهام |
| `POST /ingest/transcript` `{content}` | كشف تلقائي Fireflies/Avoma/نص «متحدث:» ← نص مطبّع + متحدثون + مسودات |
| `POST /ingest/transcript/approve` | اعتماد مسودات التفريغ (اختياريًا `meeting_title`) |
| `GET /export/notion.csv` / `.json` | مهام بأعمدة Notion العربية |
| `POST /integrations/notion/push` | دفع صفحات Notion (وضع اختبار دون env) |
| `GET /export/deck.md` / `slides.html` / `deck.pptx` | عرض أسبوعي: Gamma markdown / HTML قابل للطباعة / PPTX (stdlib zip) |
| `POST /ai/polish` `{text,tone}` | صقل كتابة رسمي/ودي/مختصر/حازم (Gemini أو بديل قواعدي) + ملاحظات التغيير |
| `POST /calendar/import` `{days}` | استيراد أحداث التقويم (14 يومًا) كمسودات اجتماعات دون تكرار — عبر Code.gs |
| `POST /integrations/webhook/test`، `GET /integrations/webhook/log`، `POST .../scan-overdue` | ويب هوك صادر Make/n8n + سجله |
| `GET /tasks/{id}` + `GET/POST /tasks/{id}/comments` `/subtasks` `/activity` `/attachments` | تعليقات/فرعيات/خط زمني/مرفقات (HTTPS فقط) |
| `GET/POST /meetings/{id}/attachments` | مرفقات الاجتماع |
| `POST/GET /invites`، `GET /onboarding`، `POST /onboarding/{item}/complete` | دعوات تُقبل عند الدخول بنفس البريد + قائمة تهيئة |
| `GET /reports/advanced` | تقارير حسب البيئة/الشخص/الشهر + مقارنة الشهر السابق |
| `POST /ai/agenda`، `GET /meetings/{id}/effectiveness`، `POST /meetings/{id}/follow-up-email` | مدرب اجتماعات: جدول أعمال/درجة فاعلية/مسودة متابعة |
| `POST /schedule/apply` `{suggestions?}` | تثبيت كتل التركيز المقترحة على المهام (`focus_block`) |

حقول مهمة إضافية: `recurrence` (يومي/أسبوعي/شهري — يُنشأ التكرار التالي عند
الإنجاز)، `blocked_by` (يُمنع الإنجاز 409 ما دام الحاجب مفتوحًا)،
`parent_task_id`، `focus_block`، `source`، `attachments`، `comments`،
`activity` — تُزامَن أعمدة إضافية في الشيت (JSON للمركّبة).

الأدوار: `admin` إدارة (كل شيء) / `member` عضو (كتابة) / `viewer` مراقب
(قراءة فقط). الأولويات: عالية/متوسطة/منخفضة. البيئات: تعليم/مبيعات/حكومي/عام.

## ربط Google Sheets (Apps Script)

1. أنشئ Google Sheet جديدًا ← Extensions ← Apps Script ← الصق `integration/Code.gs`.
2. Project Settings ← Script Properties:
   - `SYNC_TOKEN` = سر عشوائي طويل (نفس قيمة الباك إند).
   - `ADMIN_EMAILS` = بريدات الإدارة (مستلمو التقرير الأسبوعي).
3. شغّل `setupWorkbook()` مرة — آمن التكرار ولا يمس البيانات (v2 ينشئ/
   يحدّث: لوحة_المؤشرات بصيغ KPI ورسوم أصلية وحالة مزامنة، الاجتماعات،
   المهام، الأشخاص، جهات_الاتصال (مرآة)، القرارات، الدعوات، سجل_التدقيق،
   سجل_الويب_هوك، القوائم_والدليل؛ مع قوائم منسدلة عربية وتنسيق شرطي
   وتجميد/فلاتر ونطاقات مسماة وحماية تحذيرية وأعمدة جودة/روابط مرفقات).
   نسخة للصق: `integration/Munjiz_Code_v2.gs.txt`.
4. شغّل `installWeeklyTrigger()` مرة (الأحد 8 صباحًا: تذكيرات + تقرير أسبوعي).
5. Deploy ← Web app: Execute as **Me**، Access: **Anyone with the link**.
   ضع رابط `/exec` في `APPS_SCRIPT_WEBHOOK_URL` بالباك إند.
6. أضف الأشخاص الحقيقيين (الاسم/البريد/الدور/البيئة) في شيت الأشخاص —
   بريدات البذر `@example.com` تجريبية ويجب استبدالها قبل أي إرسال فعلي.
7. عيّن `APP_SECRET` في الباك إند لتفعيل تسجيل الدخول برمز بريدي.

عند الربط: الباك إند يسحب الشيت عند الإقلاع/`POST /sync` ويكتب كل تغيير
فورًا (write-through)؛ فشل الـwebhook لا يُفشل طلب المستخدم ويظهر في
`/health.last_sync_error`.

## النشر

- **Render**: `render.yaml` جاهز (Docker + health check) — املأ الأسرار في
  لوحة Render فقط.
- **Railway**: Dockerfile نفسه؛ عيّن متغيرات البيئة أعلاه و`PORT` تلقائي.
- الواجهة على Cloudflare Pages (`*.pages.dev` مسموح في CORS افتراضيًا) وتشير
  إلى عنوان الباك إند دون `/api/v1` (تُضاف تلقائيًا في الواجهة).

## ملاحظات أمان

- رموز الدخول محفوظة مجزأة (SHA-256) في Code.gs بانتهاء 10 دقائق وحد 5 محاولات.
- سجل التدقيق لا يسجل أسرارًا أبدًا (تنقية آلية) ولا يعطّل الطلب (fire-and-forget).
- حارس PII في Code.gs يرفض حقول الهوية/الجواز؛ بريدات الأشخاص محفوظة بتصميم
  النظام (رموز الدخول والتذكيرات).
- التحليل لا يرسل شيئًا لأحد؛ الاعتماد البشري وحده ينشئ المهام ويرسل.
