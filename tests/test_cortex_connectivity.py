"""
Focused regression tests for Cortex connectivity, error states, mock distinction,
CORS, and secret hygiene across backend and frontend bundle.
"""
import glob
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient

backend_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_root not in sys.path:
    sys.path.insert(0, backend_root)

from sukoon.cortex.runtime import CortexRuntime, CortexRuntimeError


class TestCortexRuntimeConnectivity(unittest.TestCase):
    def test_unconfigured_returns_unconfigured_and_never_connected(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "", "LLAMA_CPP_ENDPOINT": "", "LLAMA_CPP_MOCK_MODE": "false"}, clear=False):
            rt = CortexRuntime(mock_mode=False)
            st = rt.check_connectivity(force=True)
            self.assertEqual(st["status"], "UNCONFIGURED")
            self.assertFalse(st["connected"])
            self.assertFalse(st["is_mock"])
            with self.assertRaises(CortexRuntimeError) as ctx:
                rt.chat("hello")
            self.assertEqual(ctx.exception.http_status, 503)
            self.assertEqual(ctx.exception.code, "UNCONFIGURED")

    def test_placeholder_key_treated_as_unconfigured(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "change-me-groq-key", "LLAMA_CPP_ENDPOINT": ""}, clear=False):
            rt = CortexRuntime(mock_mode=False)
            self.assertFalse(rt.is_available)
            st = rt.check_connectivity(force=True)
            self.assertEqual(st["status"], "UNCONFIGURED")
            self.assertFalse(st["connected"])

    def test_mock_mode_visibly_distinct_from_live_connected(self):
        rt = CortexRuntime(mock_mode=True)
        self.assertFalse(rt.is_available)
        self.assertTrue(rt.is_test_mock)
        st = rt.check_connectivity(force=True)
        self.assertEqual(st["status"], "MOCK_MODE")
        self.assertFalse(st["connected"])
        self.assertTrue(st["is_mock"])
        chat_res = rt.chat("test prompt")
        self.assertEqual(chat_res["status"], "MOCK_ONLY")
        self.assertTrue(chat_res["is_mock"])

    def test_groq_auth_failure_401_never_leaks_secret(self):
        secret = "gsk_super_secret_test_value_12345"
        with patch.dict(os.environ, {"GROQ_API_KEY": secret, "GROQ_MODEL_ID": "llama-3.3-70b-versatile"}, clear=False):
            rt = CortexRuntime(mock_mode=False)
            mock_resp = MagicMock(status_code=401, text=f"Invalid key {secret}")
            with patch("httpx.Client.get", return_value=mock_resp):
                st = rt.check_connectivity(force=True)
            self.assertEqual(st["status"], "AUTH_FAILED")
            self.assertFalse(st["connected"])
            self.assertNotIn(secret, st["reason"])

            with patch("httpx.Client.post", return_value=mock_resp):
                with self.assertRaises(CortexRuntimeError) as ctx:
                    rt.chat("hello")
            self.assertEqual(ctx.exception.code, "AUTH_FAILED")
            self.assertEqual(ctx.exception.http_status, 502)
            self.assertNotIn(secret, ctx.exception.message)

    def test_groq_timeout_and_retry_cache_bypass(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_valid_format_key", "GROQ_MODEL_ID": "llama-3.3-70b-versatile"}, clear=False):
            rt = CortexRuntime(mock_mode=False, status_cache_ttl_seconds=60.0)
            with patch("httpx.Client.get", side_effect=httpx.ReadTimeout("timed out")):
                st1 = rt.check_connectivity(force=True)
            self.assertEqual(st1["status"], "TIMEOUT")
            self.assertFalse(st1["connected"])

            ok_resp = MagicMock(status_code=200)
            ok_resp.json.return_value = {"data": [{"id": "llama-3.3-70b-versatile"}]}
            with patch("httpx.Client.get", return_value=ok_resp):
                # Cached without force=True
                st_cached = rt.check_connectivity(force=False)
                self.assertEqual(st_cached["status"], "TIMEOUT")
                # Force retry clears cache and succeeds
                st_retry = rt.check_connectivity(force=True)
                self.assertEqual(st_retry["status"], "CONNECTED")
                self.assertTrue(st_retry["connected"])
                self.assertFalse(st_retry["is_mock"])

            with patch("httpx.Client.post", side_effect=httpx.ReadTimeout("chat timed out")):
                with self.assertRaises(CortexRuntimeError) as ctx:
                    rt.chat("hello")
            self.assertEqual(ctx.exception.http_status, 504)
            self.assertEqual(ctx.exception.code, "TIMEOUT")

    def test_groq_unsupported_model_and_malformed_json(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_valid_format_key", "GROQ_MODEL_ID": "nonexistent/model"}, clear=False):
            rt = CortexRuntime(mock_mode=False)
            models_resp = MagicMock(status_code=200)
            models_resp.json.return_value = {"data": [{"id": "llama-3.3-70b-versatile"}]}
            with patch("httpx.Client.get", return_value=models_resp):
                st = rt.check_connectivity(force=True)
            self.assertEqual(st["status"], "MODEL_UNSUPPORTED")
            self.assertFalse(st["connected"])

            bad_json_resp = MagicMock(status_code=200)
            bad_json_resp.json.return_value = {"unexpected": "shape"}
            with patch("httpx.Client.post", return_value=bad_json_resp):
                with self.assertRaises(CortexRuntimeError) as ctx:
                    rt.chat("hello")
            self.assertEqual(ctx.exception.code, "MALFORMED_RESPONSE")
            self.assertEqual(ctx.exception.http_status, 502)

    def test_groq_chat_success(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_valid_format_key", "GROQ_MODEL_ID": "llama-3.3-70b-versatile"}, clear=False):
            rt = CortexRuntime(mock_mode=False)
            ok_chat = MagicMock(status_code=200)
            ok_chat.json.return_value = {
                "choices": [{"message": {"content": "  Regime volatility is elevated.  "}}],
                "usage": {"total_tokens": 42},
            }
            with patch("httpx.Client.post", return_value=ok_chat):
                res = rt.chat("Summarize regime")
            self.assertEqual(res["status"], "SUCCESS")
            self.assertEqual(res["provider"], "Groq Cloud")
            self.assertEqual(res["model_id"], "llama-3.3-70b-versatile")
            self.assertFalse(res["is_mock"])
            self.assertEqual(res["response"], "Regime volatility is elevated.")
            self.assertEqual(res["tokens_used"], 42)


class TestCortexApiEndpointsAndSecurity(unittest.TestCase):
    def test_api_status_chat_cors_and_readonly_nonblocking(self):
        import sukoon.api.main as m

        client = TestClient(m.app)
        op_key = "test-operator-secret-key-0123456789abcdef"
        with patch.dict(os.environ, {"SUKOON_OPERATOR_API_KEY": op_key, "SUKOON_TESTING": "0"}, clear=False):
            # Missing operator key must still fail closed (401)
            r_unauth = client.get("/api/v1/cortex/status")
            self.assertEqual(r_unauth.status_code, 401)

            headers = {"X-Sukoon-Operator-Key": op_key}

        with patch.dict(os.environ, {"SUKOON_OPERATOR_API_KEY": op_key, "SUKOON_TESTING": "0"}, clear=False):
            with patch.object(
                m.cortex_runtime,
                "check_connectivity",
                return_value={
                    "status": "UNCONFIGURED",
                    "connected": False,
                    "is_mock": False,
                    "provider": "None",
                    "model_id": "test-model",
                    "reason": "No Cortex provider configured.",
                    "checked_at_utc": "2026-12-06T00:00:00Z",
                },
            ):
                r_status = client.get("/api/v1/cortex/status?refresh=true", headers=headers)
                self.assertEqual(r_status.status_code, 200)
                self.assertEqual(r_status.json()["status"], "UNCONFIGURED")

                r_res = client.get("/api/v1/system/resources", headers=headers)
                self.assertEqual(r_res.status_code, 200)
                self.assertEqual(r_res.json()["cortex"]["status"], "UNCONFIGURED")
                self.assertNotEqual(r_res.json()["llama_server_status"], "ONLINE_READY")

                r_agents = client.get("/api/v1/agents", headers=headers)
                self.assertEqual(r_agents.status_code, 200)

        # CORS preflight for local and Render origins
        for origin in ("http://localhost:3000", "https://sukoon-m98f.onrender.com"):
            r_opt = client.options(
                "/api/v1/cortex/chat",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Content-Type,X-Sukoon-Operator-Key",
                },
            )
            self.assertEqual(r_opt.status_code, 200)
            self.assertEqual(r_opt.headers.get("access-control-allow-origin"), origin)

    def test_frontend_bundle_has_no_provider_secrets(self):
        dist_js = glob.glob(
            os.path.join(backend_root, "..", "project-sukoon-dashboard", "dist", "assets", "*.js")
        )
        if not dist_js:
            self.skipTest("Frontend dist bundle not present")
        forbidden = ["gsk_", "GROQ_API_KEY", "CONVEX_DEPLOY_KEY", "ALPACA_PAPER_SECRET_KEY", "SUKOON_GUARDIAN_SECRET_KEY"]
        for path in dist_js:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            for token in forbidden:
                self.assertNotIn(token, content, f"Forbidden secret/key identifier '{token}' found in {path}")


if __name__ == "__main__":
    unittest.main()
