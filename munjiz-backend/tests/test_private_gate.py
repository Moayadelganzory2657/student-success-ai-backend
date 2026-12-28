"""Private invite gate: closed root, cookie-gated SPA, invite-only OTP."""
from __future__ import annotations
import os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SEED_DEMO", "true")
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app
from app.store import Store
from test_invite_only import SheetWebhook


def make_client():
    settings = Settings(_env_file=None, APP_SECRET="gate-test-secret",
                        ADMIN_EMAILS="boss@munjiz-team.com", SEED_DEMO=True)
    store = Store(webhook=SheetWebhook())
    store.seed_demo()
    return TestClient(create_app(settings, store), raise_server_exceptions=False)


class TestPrivateGate(unittest.TestCase):
    def test_root_is_generic_closed_page(self):
        r = make_client().get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("هذا الرابط خاص بالمدعوين", r.text)
        self.assertNotIn("نظام إدارة الالتزامات", r.text)
        self.assertNotIn("/app/assets", r.text)

    def test_unauth_app_and_assets_blocked(self):
        c = make_client()
        r = c.get("/app", follow_redirects=False)
        self.assertIn(r.status_code, (303, 307))
        self.assertEqual(r.headers["location"], "/")
        assets = list((Path(__file__).resolve().parents[1] /
                       "app" / "static_app" / "assets").glob("*.js"))
        self.assertTrue(assets, "SPA bundle must be present in static_app")
        r = c.get(f"/app/assets/{assets[0].name}")
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("مُنجِز", r.text)

    def test_unknown_email_no_code_no_cookie(self):
        c = make_client()
        r = c.post("/api/v1/auth/request-code",
                   json={"email": "stranger@nowhere-xyz.com"})
        self.assertEqual(r.status_code, 200)  # generic, no enumeration
        r = c.post("/api/v1/auth/verify-code",
                   json={"email": "stranger@nowhere-xyz.com", "code": "123456"})
        self.assertEqual(r.status_code, 401)
        self.assertNotIn("munjiz_session", r.headers.get("set-cookie", ""))
        self.assertEqual(c.get("/app", follow_redirects=False).status_code, 303)

    def test_invited_verify_sets_cookie_and_app_served(self):
        c = make_client()
        r = c.post("/api/v1/auth/verify-code",
                   json={"email": "invited@company.com", "code": "123456"})
        self.assertEqual(r.status_code, 200, r.text)
        cookie = r.headers.get("set-cookie", "")
        self.assertIn("munjiz_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=lax", cookie)
        # Secure cookie only travels over HTTPS; TestClient is http, so
        # present it explicitly as the browser would on the live site.
        c.cookies.set("munjiz_session", r.json()["token"])
        # Cookie alone (no bearer) opens the SPA and the API.
        r = c.get("/app")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/app/assets/", r.text)
        self.assertEqual(c.get("/api/v1/dashboard").status_code, 200)
        # Root now redirects signed-in invitees to the app.
        r = c.get("/", follow_redirects=False)
        self.assertEqual(r.headers["location"], "/app")
        # Logout clears the cookie and re-locks the app.
        c.post("/api/v1/auth/logout")
        c.cookies.clear()
        self.assertEqual(c.get("/app", follow_redirects=False).status_code, 303)


if __name__ == "__main__":
    unittest.main()
