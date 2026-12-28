"""Private invite gate: generic closed page + cookie-gated SPA serving.

The public root shows nothing of the app: only «هذا الرابط خاص بالمدعوين»
and an email+OTP form reusing the invite-only auth endpoints. The SPA
bundle (static_app/) is served under /app only with a valid signed
session cookie (set by verify-code); unauthenticated requests redirect
to the gate (assets get 403).
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.auth import TokenError, verify_token

COOKIE_NAME = "munjiz_session"
STATIC_DIR = Path(__file__).resolve().parent / "static_app"

_GATE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; "
             "script-src 'unsafe-inline'; connect-src 'self'; "
             "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
_APP_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline' "
            "https://fonts.googleapis.com; font-src 'self' "
            "https://fonts.gstatic.com; img-src 'self' data: blob:; "
            "connect-src 'self'; media-src 'self' blob:; "
            "worker-src 'self'; manifest-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'")

GATE_HTML = """<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>رابط خاص</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;
background:#0b3b39;color:#e8f2f1;font-family:system-ui,sans-serif}
.card{background:#fff;color:#12312f;border-radius:18px;padding:32px;
width:min(92vw,380px);box-shadow:0 20px 60px rgba(0,0,0,.35)}
h1{font-size:22px;margin:0 0 8px}p{color:#4b6663;line-height:1.7;margin:0 0 18px}
label{display:block;font-weight:700;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:12px;border:1px solid #c8d8d5;
border-radius:10px;font-size:16px}
button{width:100%;margin-top:18px;padding:13px;border:0;border-radius:10px;
background:#14919b;color:#fff;font-weight:800;font-size:16px;cursor:pointer}
button:disabled{opacity:.55}.msg{margin-top:14px;font-size:14px;min-height:20px}
.hidden{display:none}
</style></head><body><main class="card">
<h1>هذا الرابط خاص بالمدعوين</h1>
<p>الدخول بالدعوة فقط. إذا كنت مدعوًا، أدخل بريدك وسيصلك رمز تحقق.</p>
<form id="f1"><label for="email">البريد الإلكتروني</label>
<input id="email" type="email" required autocomplete="email" dir="ltr">
<button id="b1" type="submit">إرسال رمز التحقق</button></form>
<form id="f2" class="hidden"><label for="code">رمز التحقق (6 أرقام)</label>
<input id="code" inputmode="numeric" autocomplete="one-time-code" required dir="ltr">
<button id="b2" type="submit">دخول</button></form>
<div class="msg" id="msg" role="status"></div></main>
<script>
const $=id=>document.getElementById(id);
async function post(path,body){const r=await fetch(path,{method:'POST',
headers:{'Content-Type':'application/json'},credentials:'same-origin',
body:JSON.stringify(body)});let d={};try{d=await r.json()}catch(e){}
if(!r.ok)throw new Error(d.message_ar||'حدث خطأ؛ حاول مرة أخرى.');return d}
$('f1').addEventListener('submit',async e=>{e.preventDefault();
$('b1').disabled=true;$('msg').textContent='';
try{const d=await post('/api/v1/auth/request-code',{email:$('email').value.trim()});
$('msg').textContent=d.message_ar||'إذا كان بريدك مدعوًا فسيصلك رمز تحقق.';
$('f1').classList.add('hidden');$('f2').classList.remove('hidden');$('code').focus();
}catch(err){$('msg').textContent=err.message}finally{$('b1').disabled=false}});
$('f2').addEventListener('submit',async e=>{e.preventDefault();
$('b2').disabled=true;$('msg').textContent='';
try{const d=await post('/api/v1/auth/verify-code',
{email:$('email').value.trim(),code:$('code').value.trim()});
try{if(d.token)sessionStorage.setItem('munjiz_token',d.token);
if(d.user)sessionStorage.setItem('munjiz_user',JSON.stringify(d.user));}catch(_){}
location.replace('/app');
}catch(err){$('msg').textContent=err.message;$('b2').disabled=false}});
</script></body></html>"""


def session_claims(request: Request, secret: str) -> dict | None:
    """Valid signed session cookie claims, else None."""
    token = request.cookies.get(COOKIE_NAME, "")
    if not token or not secret:
        return None
    try:
        return verify_token(secret, token)
    except TokenError:
        return None


def gate_response() -> HTMLResponse:
    return HTMLResponse(GATE_HTML, headers={
        "Content-Security-Policy": _GATE_CSP, "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex, nofollow"})


def serve_app(request: Request, secret: str, auth_enabled: bool,
              subpath: str = "") -> Response:
    """Serve SPA index/assets only with a valid session cookie.

    Demo mode (auth disabled, local only) serves openly, mirroring the API.
    """
    if auth_enabled and session_claims(request, secret) is None:
        if subpath:  # asset/deep request: hard 403, no bundle leak
            return Response("رابط خاص بالمدعوين.", status_code=403,
                            media_type="text/plain; charset=utf-8",
                            headers={"Cache-Control": "no-store"})
        return RedirectResponse("/", status_code=303)
    rel = subpath.strip("/") or "index.html"
    target = (STATIC_DIR / rel).resolve()
    if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
        return Response(status_code=404)
    if not target.is_file():
        # SPA fallback for unknown non-asset paths.
        if "." in Path(rel).name:
            return Response(status_code=404)
        target = STATIC_DIR / "index.html"
        if not target.is_file():
            return Response("التطبيق غير مهيأ بعد.", status_code=503,
                            media_type="text/plain; charset=utf-8")
    media = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    if target.suffix == ".js":
        media = "text/javascript; charset=utf-8"
    elif target.suffix in (".html", ".css"):
        media = f"text/{target.suffix[1:]}; charset=utf-8"
    elif target.suffix == ".webmanifest":
        media = "application/manifest+json; charset=utf-8"
    return Response(target.read_bytes(), media_type=media, headers={
        "Content-Security-Policy": _APP_CSP, "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex, nofollow"})
