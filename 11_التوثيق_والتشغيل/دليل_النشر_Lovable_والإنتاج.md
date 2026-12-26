# دليل النشر على Lovable والإنتاج — المعمارية الهجينة والربط عبر GitHub وGoogle Sheets

**المشروع:** نظام مجموعة مدارس الرياض للتنبؤ بالتعثر الدراسي والتدخل المبكر (MBA AI Strategy)  
**إعداد ومواءمة المنهج:** مستند إلى المحاضرة الثانية (`lect_2.pptx`: الحوسبة السحابية الهجينة وPaaS/SaaS وأمن العزل) وأسئلة الميد ترم (Q4 وQ6)

---

## 1. الإجابة التقنية المباشرة: هل يعمل المشروع على Lovable وكيف يُنشر؟

### أ. التوافق المباشر مع Lovable
- **هل يمكن تشغيل تطبيق Python / Streamlit ونماذج `scikit-learn` (`.joblib`) مباشرة داخل Lovable؟**  
  **لا.** منصة **Lovable** تبني وتستضيف تطبيقات ويب أمامية مبنية بـ **React + TypeScript + Vite + Tailwind CSS** (مع تكامل اختياري مع Supabase/Edge Functions)، ولا توفّر بيئة تشغيل Python أو خادم Streamlit أو مكتبات التعلم الآلي (`scikit-learn` / `pandas` / `joblib`).
- **هل يمكن نشر المشروع على Lovable بشكل كامل واحترافي؟**  
  **نعم — عبر المعمارية الهجينة المفصولة (`Split-Stack Architecture`):**
  1. **الواجهة الأمامية (`frontend/`) على Lovable:** تطبيق React 18 + TypeScript 5 + Vite 5 + Tailwind CSS v3 عربي كامل (`RTL`) مصمم خصيصاً لـ Lovable.
  2. **الخادم الخلفي (`backend/api/main.py`) على استضافة Python سحابية:** خادم **FastAPI** يحمّل نماذج `.joblib`، ومصفوفة المقرر، والمصادر العلمية، ومحرك التقارير، وGoogle Sheets، على منصة مثل **Render** أو **Railway** أو **Fly.io** أو **Google Cloud Run**.

### ب. المواءمة مع مقرر الذكاء الاصطناعي (`lect_2.pptx` + الميد ترم Q4/Q6)
تُجسّد هذه المعمارية نموذج **السحابة الهجينة (`Hybrid Cloud`)** و**الخدمات السحابية (`SaaS + PaaS`)** التي تناولتها المحاضرة الثانية:
- **الواجهة السحابية (`SaaS / Static Edge` على Lovable):** استجابة سريعة للوحة القيادة، بدون صيانة خوادم محلية.
- **منصة الخدمات الخلفية (`PaaS` على Render/Cloud Run):** تشغيل نماذج التعلم الآلي وخطط التحسين بتوسع مرن (`Scalability`) وتحويل التكاليف من رأسمالية (`CAPEX`) إلى تشغيلية (`OPEX`).
- **العزل والخصوصية (`PDPL & Multi-Tenant Isolation` — سؤال الميد ترم Q6):** تبقى بيانات الطلاب مجهّلة الهوية (`STU-XXXX`) بدون أي أعمدة PII، ولا تُخزّن مفاتيح AI أو اعتمادات Google في المتصفح (`localStorage` أو متغيرات `VITE_*`).

---

## 2. دليل النشر السلس عبر GitHub وLovable (استراتيجية توفير الرصيد / Credits)

بما أن حسابك في **Lovable** مرتبط بحسابك في **GitHub**، فإن أفضل طريقة لتوفير رصيد Lovable (Credits) هي **عدم مطالبة Lovable بإعادة توليد الواجهة عبر الأوامر النصية (Prompts)**، بل دفع مجلد `frontend/` الجاهز مباشرة إلى المستودع المرتبط في GitHub ليقوم Lovable بسحب الكود وبنائه ونشره تلقائياً عبر **GitHub Two-Way Sync**.

### تنبيه هيكلي حرج لـ Lovable
تتوقع منصة Lovable وجود ملفات `package.json` و`index.html` و`vite.config.ts` و`src/` في **الجذر الرئيسي (`Root`)** للمستودع المرتبط بها في GitHub. إذا دفعت المشروع الكامل كله دون فصل أو توجيه، لن يكتشف Lovable مشروع React تلقائياً. لذلك اتبع أحد الخيارين التاليين:

#### الخيار الأول (الأبسط والموصى به): مستودع GitHub مخصص للواجهة المرتبطة بـ Lovable
1. أنشئ مشروعاً/مستودعاً مرتبطاً بـ Lovable (أو استخدم المستودع المربوط حالياً في حسابك).
2. انسخ محتويات المجلد `Riyadh_Schools_AI_MBA_Project/frontend/` فقط إلى جذر ذلك المستودع (بحيث تصبح `package.json`, `index.html`, `tailwind.config.js`, `src/` في الجذر مباشرة)، مع التأكد من وجود `.gitignore` لمنع رفع `node_modules/` أو `.env`.
3. ادفع الكود إلى GitHub:
   ```powershell
   git add .
   git commit -m "Deploy Riyadh Schools Arabic RTL Lovable frontend"
   git push origin main
   ```
4. إذا كان المشروع في مستودع Monorepo واحد وتريد دفع `frontend/` فقط إلى مستودع Lovable، استخدم:
   ```powershell
   git subtree push --prefix=Riyadh_Schools_AI_MBA_Project/frontend lovable-origin main
   ```
5. افتح مشروعك في Lovable (`https://lovable.dev/dashboard`) وستظهر التحديثات تلقائياً عبر المزامنة الثنائية مع GitHub، دون استهلاك أي رصيد prompts في كتابة الكود!

### إعداد متغير الربط في Lovable
في إعدادات المشروع داخل Lovable (أو في ملف `.env` عند التشغيل المحلي):
- أضف متغير البيئة:
  ```env
  VITE_API_BASE_URL=https://your-fastapi-backend.onrender.com
  ```
- **تحذير أمني:** لا تضع أبداً `AI_API_KEY` أو `GOOGLE_SHEETS_CREDENTIALS_JSON` في متغيرات `VITE_*` لأنها تُدمج في شيفرة المتصفح العامة! تُدار المفاتيح الحساسة فقط في بيئة خادم FastAPI أو تُدخل مؤقتاً في ذاكرة الجلسة.

### إعداد CORS في الخادم الخلفي (`FastAPI`)
يأتي الخادم الخلفي (`backend/core/config.py` و`backend/api/main.py`) مضبوطاً مسبقاً على قبول نطاقات Lovable عبر التعبير النمطي:
```python
CORS_ORIGIN_REGEX = r"https://.*\.(lovable\.app|lovableproject\.com)$"
```
وإذا قمت بربط نطاق مخصص (`Custom Domain`) للمدرسة في Lovable، أضفه إلى متغير البيئة `CORS_ORIGINS` في خادم FastAPI.

---

## 3. نشر الخادم الخلفي (`FastAPI + ML Models`) على السحابة

### أ. النشر على Render أو Railway (الأسرع)
1. ارفع مجلد المشروع (`Riyadh_Schools_AI_MBA_Project`) — متضمناً `backend/` و`03_البيانات/` و`04_نموذج_التعلم_الآلي/` و`02_الدراسات_السابقة/المصادر_النفسية_والاجتماعية/` و`11_التوثيق_والتشغيل/` — إلى مستودع GitHub خاص بالخادم.
2. اختر بيئة **Python 3.12** (مهم للحفاظ على توافق `.joblib`).
3. **أمر البناء (`Build Command`):**
   ```bash
   pip install -r 11_التوثيق_والتشغيل/requirements.txt
   ```
   *(أضف `gspread google-auth` إلى `requirements.txt` إذا أردت تفعيل الربط الحي بـ Google Sheets من الخادم).*
4. **أمر التشغيل (`Start Command`):**
   ```bash
   uvicorn backend.api.main:app --host 0.0.0.0 --port $PORT
   ```
5. تأكد من نجاح النشر بزيارة:
   - `https://<your-backend>/api/v1/health`
   - `https://<your-backend>/docs`

### ب. النشر عبر Docker / Google Cloud Run
```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir -r "11_التوثيق_والتشغيل/requirements.txt"
EXPOSE 8000
CMD ["uvicorn", "backend.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

---

## 4. إعداد التكامل مع Google Sheets (طريقتا Service Account وLovable Connectors)

يدعم النظام آليتي عمل متكاملتين للربط مع **Google Sheets** بما يتماشى مع ربطك لحسابك الأساسي ومع متطلبات حماية البيانات (PDPL):

### المسار الأول (الموصى به للإنتاج والمدارس): FastAPI Service Account
1. افتح **Google Cloud Console** وأنشئ مشروعاً (أو استخدم مشروعك القائم).
2. فعّل واجهتي البرمجة:
   - **Google Sheets API**
   - **Google Drive API**
3. من **IAM & Admin → Service Accounts** أنشئ حساب خدمة (`riyadh-schools-sheets-sync`) وأنشئ مفتاحاً بصيغة **JSON**.
4. افتح جدول Google Sheet المستهدف في حسابك الأساسي واضغط **Share (مشاركة)** ثم أضف البريد الإلكتروني لحساب الخدمة (`client_email` الموجود داخل ملف JSON) بصلاحية **Editor**.
5. على خادم FastAPI، ضع محتوى JSON كاملاً في متغير البيئة `GOOGLE_SHEETS_CREDENTIALS_JSON` (أو مسار الملف في `GOOGLE_SHEETS_CREDENTIALS_PATH`)، وثبّت الحزمتين الاختياريتين:
   ```bash
   pip install gspread google-auth
   ```
6. **البديل المحلي التلقائي (`Local Fallback`):** إذا لم تتوفر الحزمتان أو الاعتماد، لا يتعطل النظام أبداً؛ بل ينشئ ملفات `.csv` (UTF-8 BOM) و`.xlsx` جاهزة للتنزيل والاستيراد الفوري في Google Sheets عبر واجهة `SheetTransport`.

### المسار الثاني: استخدام موصّلات Lovable (`Lovable Connectors`) مع حساب Google الأساسي
عند ربط حسابك الأساسي في **Lovable Connectors** (`https://lovable.dev/dashboard` → Connectors):
- يمكنك قراءة/عرض بيانات Google Sheets المصرّح بها لحسابك داخل بيئة Lovable بأمان دون كشف مفاتيح `Service Account` داخل كود العميل.
- **ضوابط السلامة الإلزامية عند استخدام موصّل Lovable مع FastAPI:**
  1. **تنقية البيانات قبل الإرسال (PDPL):** تأكد من أن ورقة `Students` تحتوي فقط على معرّف مجهّل (`STU-XXXX` أو `UPL-XXXX`) وسمات النموذج، وخالية تماماً من أعمدة الاسم/البريد/الجوال/الهوية الوطنية.
  2. **فصل المهام:** يقرأ الموصّل أو الواجهة البيانات المجهّلة، ثم يرسلها إلى نقطة `POST /api/v1/predict/batch` في FastAPI لحساب احتمالية التعثر وبناء خطة التحسين المؤصلة، ثم يكتب النتائج المجهّلة في ورقة `AI_Intervention_Sync`.
  3. **تجنّب تخزين أسرار الخادم في المتصفح:** إذا استخدمت واجهة إدخال JSON في صفحة `مزامنة Google Sheets` بالواجهة الأمامية، فإن الكود الحالي يحتفظ بها **في ذاكرة React المؤقتة فقط** ولا يكتبها في `localStorage` أو القرص.

---

## 5. بدائل استضافة تطبيق Streamlit (`05_التطبيق\app.py`)

إذا رغبت في نشر نسخة **Streamlit** جنباً إلى جنب مع نسخة **Lovable + FastAPI**:
1. **Streamlit Community Cloud (`share.streamlit.io`):**
   - اربط مستودع GitHub، وحدد ملف التشغيل الرئيسي: `Riyadh_Schools_AI_MBA_Project/05_التطبيق/app.py`.
   - ضع نسخة من `11_التوثيق_والتشغيل/requirements.txt` في الجذر مع تحديد Python `3.12`، وأضف أسرار `AI_API_KEY` و`GOOGLE_SHEETS_CREDENTIALS_JSON` في قسم **Secrets** داخل لوحة Streamlit Cloud.
2. **Docker على Render / Railway / Azure Container Apps / Cloud Run:**
   ```bash
   streamlit run "05_التطبيق/app.py" --server.headless true --server.address 0.0.0.0 --server.port $PORT
   ```

---

## 6. ملخص متغيرات البيئة (`Environment Variables Checklist`)

### خادم FastAPI (`backend/.env` — مستبعد من Git)
| المتغير | الوظيفة | القيمة الافتراضية |
| :--- | :--- | :--- |
| `AI_PROVIDER` | مزوّد تقارير الذكاء الاصطناعي (`local_fallback`, `openai`, `gemini`, `anthropic`, `openai_compatible`) | `local_fallback` |
| `AI_API_KEY` | مفتاح API السري على الخادم (اختياري) | `""` |
| `AI_MODEL` | اسم النموذج المختار | تلقائي حسب المزوّد |
| `AI_BASE_URL` | عنوان النقطة المخصصة لمزوّد `openai_compatible` | `""` |
| `GOOGLE_SHEETS_CREDENTIALS_JSON` | نص JSON لاعتماد Service Account | `""` |
| `GOOGLE_SHEETS_CREDENTIALS_PATH` | مسار ملف JSON على الخادم (بديل) | `""` |
| `CORS_ORIGINS` | قائمة النطاقات المسموحة إضافةً لنطاقات Lovable | `http://localhost:5173,...` |

### الواجهة الأمامية (`frontend/.env` — مستبعد من Git)
| المتغير | الوظيفة | القيمة الافتراضية |
| :--- | :--- | :--- |
| `VITE_API_BASE_URL` | عنوان خادم FastAPI المنشور | `http://localhost:8000` |
