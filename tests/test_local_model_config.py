"""Local discovery, private settings, and the adapter's small HTTP surface."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.cowork_agent.adapters.local import config, routes


class _LocalModelTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {
            "QUIRQ_STATE_ROOT": self.temp.name,
            "XO_LOCAL_ENABLED": "false",
            "XO_LOCAL_BASE_URL": config.DEFAULT_BASE_URL,
            "XO_LOCAL_MODEL": "",
            "XO_LOCAL_API_KEY": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.real_client = httpx.AsyncClient

    def mock_http(self, handler):
        transport = httpx.MockTransport(handler)
        mocked = patch.object(config.httpx, "AsyncClient", side_effect=lambda **kwargs: self.real_client(transport=transport, **kwargs))
        mocked.start()
        self.addCleanup(mocked.stop)

    def good_server(self, request):
        return httpx.Response(200, json={"data": [{"id": "local-qwen"}]})


class LocalModelConfigTests(_LocalModelTestCase):
    def test_normalizes_loopback_and_rejects_remote_and_credential_urls(self):
        self.assertEqual(config.normalize_base_url("http://localhost:8090/"), config.DEFAULT_BASE_URL)
        self.assertEqual(config.normalize_base_url("http://[::1]:1234/v1/"), "http://[::1]:1234/v1")
        for value in (
            "https://example.com/v1", "http://192.168.1.1:1234", "file:///models",
            "http://127.0.0.1:1234@evil.example/v1", "http://secret@localhost:8090",
            "http://127.0.0.1:8090/v1?key=secret", "http://127.0.0.1:8090/v1#x",
            "http://127.0.0.1:8090/v1/chat/completions", "http://127.0.0.1:0",
            "http://localhost:8090/\n", "http://localhost:99999",
        ):
            with self.subTest(value=value), self.assertRaises(config.LocalModelConfigError):
                config.normalize_base_url(value)

    def test_environment_seeds_fresh_config(self):
        with patch.dict(os.environ, {"XO_LOCAL_ENABLED": "true", "XO_LOCAL_MODEL": "local-qwen", "XO_LOCAL_API_KEY": "secret"}):
            read = config.read_config()
        self.assertEqual((read["enabled"], read["model"], read["api_key"]), (True, "local-qwen", "secret"))

    def test_discovery_sends_only_models_to_loopback_and_masks_key(self):
        requests = []
        def handler(request):
            requests.append(request)
            return self.good_server(request)
        self.mock_http(handler)
        response = asyncio.run(config.test_config({
            "enabled": True, "base_url": "http://localhost:8090", "model": "local-qwen", "api_key": "secret-value",
        }))
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), "http://127.0.0.1:8090/v1/models")
        self.assertEqual(requests[0].method, "GET")
        self.assertEqual(requests[0].headers["authorization"], "Bearer secret-value")
        self.assertTrue(response["health"]["usable"])
        self.assertTrue(response["api_key_set"])
        self.assertNotIn("secret-value", json.dumps(response))
        self.assertFalse(config.config_path().exists())

    def test_key_is_private_preserved_when_omitted_and_cleared_explicitly(self):
        self.mock_http(self.good_server)
        asyncio.run(config.save_config({"enabled": True, "model": "local-qwen", "api_key": "secret-value"}))
        self.assertEqual(config.config_path(), Path(self.temp.name) / "secrets" / "local-model.json")
        self.assertEqual(config.read_config()["api_key"], "secret-value")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(config.config_path().stat().st_mode), 0o600)
        response = asyncio.run(config.save_config({"model": "local-qwen"}))
        self.assertTrue(response["api_key_set"])
        self.assertEqual(config.read_config()["api_key"], "secret-value")
        response = asyncio.run(config.save_config({"api_key": "", "enabled": False}))
        self.assertFalse(response["api_key_set"])
        with patch.dict(os.environ, {"XO_LOCAL_API_KEY": "old-env-secret", "XO_LOCAL_ENABLED": "true"}):
            self.assertEqual(config.read_config()["api_key"], "")
            self.assertFalse(config.read_config()["enabled"])
        self.assertEqual(list(config.config_path().parent.glob("*.tmp")), [])

    def test_unsaved_test_preserves_saved_settings_and_key(self):
        self.mock_http(self.good_server)
        asyncio.run(config.save_config({"model": "local-qwen", "api_key": "secret-value"}))
        before = config.config_path().read_bytes()
        response = asyncio.run(config.test_config({"enabled": True, "api_key": "unsaved-secret"}))
        self.assertTrue(response["health"]["usable"])
        self.assertEqual(config.config_path().read_bytes(), before)
        self.assertEqual(config.read_config()["api_key"], "secret-value")

    def test_failed_server_does_not_prevent_saving(self):
        def unavailable(request):
            raise httpx.ConnectError("unreachable", request=request)
        self.mock_http(unavailable)
        response = asyncio.run(config.save_config({"enabled": True, "model": "local-qwen"}))
        self.assertFalse(response["health"]["usable"])
        self.assertIn("Could not reach", response["health"]["why_not"])
        self.assertEqual(config.read_config()["model"], "local-qwen")

    def test_redirects_do_not_forward_the_credential(self):
        requests = []
        def redirect(request):
            requests.append(request)
            return httpx.Response(307, headers={"Location": "https://example.com/v1/models"})
        self.mock_http(redirect)
        response = asyncio.run(config.test_config({"api_key": "secret-value"}))
        self.assertEqual(len(requests), 1)
        self.assertFalse(response["health"]["usable"])
        self.assertIn("HTTP 307", response["health"]["why_not"])

    def test_authentication_error_does_not_return_server_response_or_key(self):
        self.mock_http(lambda request: httpx.Response(401, text="raw server error secret-value"))
        response = asyncio.run(config.test_config({"api_key": "secret-value"}))
        self.assertFalse(response["health"]["usable"])
        self.assertIn("API key", response["health"]["why_not"])
        self.assertNotIn("secret-value", json.dumps(response))

    def test_invalid_model_list_is_unusable(self):
        self.mock_http(lambda request: httpx.Response(200, json={"not_openai": ["local-qwen"]}))
        response = asyncio.run(config.test_config({"enabled": True}))
        self.assertFalse(response["health"]["usable"])
        self.assertEqual(response["models"], [])

    def test_discovery_requires_enabled_and_available_model(self):
        self.mock_http(self.good_server)
        for candidate in ({"enabled": False, "model": ""}, {"enabled": True, "model": "missing"}):
            with self.subTest(candidate=candidate):
                response = asyncio.run(config.discover({**config.read_config(), **candidate}))
                self.assertFalse(response["health"]["usable"])
                self.assertTrue(response["health"]["why_not"])

    def test_blank_model_uses_first_loaded_model_and_test_works_before_enabling(self):
        self.mock_http(self.good_server)
        response = asyncio.run(config.test_config({}))
        self.assertTrue(response["health"]["usable"])
        self.assertFalse(response["enabled"])
        self.assertEqual(response["model"], "local-qwen")
        self.assertEqual(config.read_config()["model"], "")

    def test_corrupt_state_is_not_overwritten(self):
        path = config.config_path()
        path.parent.mkdir(parents=True)
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(config.LocalModelConfigError):
            asyncio.run(config.save_config({"enabled": True}))
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_invalid_fields_do_not_echo_secrets_or_write(self):
        for candidate in ({"api_key": "private\nvalue"}, {"api_key": "private\u2603value"}, {"enabled": "true"}, {"unknown": "secret-value"}):
            with self.subTest(candidate=candidate), self.assertRaises(config.LocalModelConfigError) as raised:
                asyncio.run(config.save_config(candidate))
            self.assertNotIn("secret-value", str(raised.exception))
        self.assertFalse(config.config_path().exists())


class LocalModelRoutesTests(_LocalModelTestCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(routes.router)
        self.client = TestClient(app, base_url="http://localhost:8000")

    def test_routes_get_save_and_test(self):
        self.mock_http(self.good_server)
        response = self.client.put("/api/chat/local-model", json={"enabled": True, "model": "local-qwen", "api_key": "secret-value"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["health"]["usable"])
        self.assertNotIn("secret-value", response.text)
        response = self.client.get("/api/chat/local-model")
        self.assertTrue(response.json()["api_key_set"])
        response = self.client.post("/api/chat/local-model/test", json={"model": "missing"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["health"]["usable"])
        self.assertEqual(config.read_config()["model"], "local-qwen")

    def test_route_rejects_cross_origin_non_json_and_remote(self):
        self.assertEqual(self.client.put("/api/chat/local-model", content="{}").status_code, 415)
        response = self.client.put("/api/chat/local-model", json={}, headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/api/chat/local-model/test", json={"base_url": "https://example.com/v1", "api_key": "secret-value"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("secret-value", response.text)
        self.assertFalse(config.config_path().exists())


if __name__ == "__main__":
    unittest.main()
