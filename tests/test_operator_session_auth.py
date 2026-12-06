"""
Focused tests for operator HttpOnly session authentication, CSRF protection,
401 vs 403 handling, exact-origin CORS, and frontend bundle secret hygiene.
"""
import glob
import os
import sys
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.api.session_auth import (
    SESSION_COOKIE_NAME,
    create_session_token,
    verify_session_token,
)


class TestOperatorSessionAuth(unittest.TestCase):
    OP_KEY = "operator-secret-key-minimum-32-chars-0123"
    GUARD_KEY = "guardian-secret-key-minimum-32-chars-9876"
    SESS_SECRET = "session-signing-secret-minimum-32-chars-5555"

    def _env(self, deploy_env="LOCAL_DEVELOPMENT"):
        return {
            "SUKOON_DEPLOY_ENV": deploy_env,
            "SUKOON_TESTING": "0",
            "SUKOON_ALLOW_LOCAL_DEV_AUTH_BYPASS": "0",
            "SUKOON_OPERATOR_API_KEY": self.OP_KEY,
            "SUKOON_GUARDIAN_SECRET_KEY": self.GUARD_KEY,
            "SUKOON_SESSION_SECRET": self.SESS_SECRET,
        }

    def test_login_session_protected_routes_csrf_and_logout(self):
        import sukoon.api.main as m

        with patch.dict(os.environ, self._env(), clear=False):
            client = TestClient(m.app)

            # 1. Unauthenticated session check returns 200 authenticated=False (no 401 flood)
            r_sess0 = client.get("/api/v1/auth/session")
            self.assertEqual(r_sess0.status_code, 200)
            self.assertFalse(r_sess0.json()["authenticated"])

            # 2. Protected routes fail closed with 401 when unauthenticated
            for path in (
                "/api/v1/guardian/status",
                "/api/v1/autonomous/status",
                "/api/v1/portfolio/paper",
                "/api/v1/events",
                "/api/v1/telegram/status",
            ):
                r = client.get(path)
                self.assertEqual(r.status_code, 401, f"Expected 401 on {path}, got {r.status_code}")

            # 3. Wrong operator key -> 401; Guardian secret -> 403
            r_bad = client.post("/api/v1/auth/login", json={"operator_key": "wrong-key"})
            self.assertEqual(r_bad.status_code, 401)
            r_guard = client.post("/api/v1/auth/login", json={"operator_key": self.GUARD_KEY})
            self.assertEqual(r_guard.status_code, 403)
            self.assertIn("Guardian secret", r_guard.json()["detail"])

            # 4. Valid login sets HttpOnly cookie and returns csrf_token
            r_ok = client.post("/api/v1/auth/login", json={"operator_key": self.OP_KEY})
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertTrue(body["authenticated"])
            self.assertTrue(body["csrf_token"])
            set_cookie = r_ok.headers.get("set-cookie", "")
            self.assertIn(f"{SESSION_COOKIE_NAME}=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)

            # 5. Protected GET routes succeed using only the HttpOnly session cookie
            for path in (
                "/api/v1/guardian/status",
                "/api/v1/autonomous/status",
                "/api/v1/portfolio/paper",
                "/api/v1/events",
                "/api/v1/telegram/status",
            ):
                r = client.get(path)
                self.assertEqual(r.status_code, 200, f"Expected 200 on {path}, got {r.status_code}: {r.text}")

            # 6. State-changing POST without CSRF token -> 403; with CSRF token -> 200
            r_nocsrf = client.post(
                "/api/v1/system/pause",
                json={"reason": "test", "authorized_by": "test"},
            )
            self.assertEqual(r_nocsrf.status_code, 403)
            self.assertIn("CSRF", r_nocsrf.json()["detail"])

            r_csrf = client.post(
                "/api/v1/system/pause",
                json={"reason": "test", "authorized_by": "test"},
                headers={"X-Sukoon-CSRF-Token": body["csrf_token"]},
            )
            self.assertEqual(r_csrf.status_code, 200)
            # Resume back cleanly
            client.post("/api/v1/system/resume", headers={"X-Sukoon-CSRF-Token": body["csrf_token"]})

            # 7. Logout requires CSRF and clears cookie
            r_logout_nocsrf = client.post("/api/v1/auth/logout")
            self.assertEqual(r_logout_nocsrf.status_code, 403)

            r_logout = client.post(
                "/api/v1/auth/logout",
                headers={"X-Sukoon-CSRF-Token": body["csrf_token"]},
            )
            self.assertEqual(r_logout.status_code, 200)
            self.assertFalse(r_logout.json()["authenticated"])

            # After logout, protected routes return 401 again
            r_after = client.get("/api/v1/guardian/status")
            self.assertEqual(r_after.status_code, 401)

    def test_session_expiry_returns_401(self):
        import sukoon.api.main as m

        token, _ = create_session_token(self.SESS_SECRET, ttl_seconds=-10)
        payload, err = verify_session_token(token, self.SESS_SECRET)
        self.assertIsNone(payload)
        self.assertEqual(err, "SESSION_EXPIRED")

        with patch.dict(os.environ, self._env(), clear=False):
            client = TestClient(m.app)
            client.cookies.set(SESSION_COOKIE_NAME, token)
            r_sess = client.get("/api/v1/auth/session")
            self.assertEqual(r_sess.status_code, 200)
            self.assertFalse(r_sess.json()["authenticated"])
            self.assertEqual(r_sess.json()["reason"], "SESSION_EXPIRED")

            r_prot = client.get("/api/v1/guardian/status")
            self.assertEqual(r_prot.status_code, 401)
            self.assertIn("expired", r_prot.json()["detail"].lower())

    def test_deployed_cookie_flags_and_exact_origin_cors(self):
        import sukoon.api.main as m

        with patch.dict(os.environ, self._env(deploy_env="DEPLOYED_PAPER"), clear=False):
            client = TestClient(m.app)
            r_ok = client.post("/api/v1/auth/login", json={"operator_key": self.OP_KEY})
            self.assertEqual(r_ok.status_code, 200)
            set_cookie = r_ok.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("Secure", set_cookie)
            self.assertIn("SameSite=none", set_cookie)

            # Allowed exact origin
            r_cors_ok = client.options(
                "/api/v1/auth/login",
                headers={
                    "Origin": "https://sukoon-m98f.onrender.com",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Content-Type,X-Sukoon-CSRF-Token",
                },
            )
            self.assertEqual(r_cors_ok.status_code, 200)
            self.assertEqual(r_cors_ok.headers.get("access-control-allow-origin"), "https://sukoon-m98f.onrender.com")
            self.assertEqual(r_cors_ok.headers.get("access-control-allow-credentials"), "true")

            # Disallowed origin must not receive allow-origin
            r_cors_bad = client.options(
                "/api/v1/auth/login",
                headers={
                    "Origin": "https://evil.example.com",
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertIsNone(r_cors_bad.headers.get("access-control-allow-origin"))

    def test_built_frontend_contains_no_operator_key_or_session_storage(self):
        dist_js = glob.glob(
            os.path.join(backend_root, "..", "project-sukoon-dashboard", "dist", "assets", "*.js")
        )
        if not dist_js:
            self.skipTest("Frontend dist bundle not present")
        forbidden = [
            "sukoon_operator_session_key",
            "VITE_SUKOON_OPERATOR_KEY",
            "X-Sukoon-Operator-Key",
            "SUKOON_SESSION_SECRET",
            "GROQ_API_KEY",
            "CONVEX_DEPLOY_KEY",
        ]
        for path in dist_js:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            for tok in forbidden:
                self.assertNotIn(tok, content, f"Forbidden token '{tok}' found in {path}")


if __name__ == "__main__":
    unittest.main()
