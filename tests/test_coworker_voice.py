"""Voice sessions for the coworker UI (``services/coworker/voice`` and its
route): the gateway is faked with httpx.MockTransport; the key is read the
way Space reads it for every XO call, and never returned."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.coworker import voice

KEY = "ak_test_voice_key"


def gateway(status: int = 200, seen: list | None = None):
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, text="no")
        return httpx.Response(200, json={"client_secret": {"value": "rt_abc", "expires_at": 1700000060}})
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def mint(client, base="https://gw.example/v1", key=KEY):
    with mock.patch.dict(os.environ, {"XO_VOICE_API_BASE": base} if base else {}, clear=False), \
         mock.patch.object(voice, "api_key", return_value=key):
        if not base:
            os.environ.pop("XO_VOICE_API_BASE", None)
        return asyncio.run(voice.mint_session(client))


class MintTests(unittest.TestCase):
    def test_mints_with_the_key_and_returns_only_the_secret(self) -> None:
        seen: list[httpx.Request] = []
        out = mint(gateway(seen=seen))
        self.assertEqual(out, {"url": "wss://gw.example/v1/realtime", "client_secret": "rt_abc",
                               "expires_at": 1700000060})
        self.assertEqual(str(seen[0].url), "https://gw.example/v1/realtime/sessions")
        self.assertEqual(seen[0].headers["authorization"], f"Bearer {KEY}")
        body = json.loads(seen[0].content)
        self.assertEqual(body["turn_detection"], {"type": "server_vad"})
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertNotIn(KEY, json.dumps(out))

    def test_off_without_a_base_url(self) -> None:
        with self.assertRaises(voice.VoiceUnavailable) as caught:
            mint(gateway(), base=None)
        self.assertEqual((caught.exception.code, caught.exception.status), ("voice_not_configured", 503))

    def test_needs_a_key(self) -> None:
        with self.assertRaises(voice.VoiceUnavailable) as caught:
            mint(gateway(), key=None)
        self.assertEqual((caught.exception.code, caught.exception.status), ("voice_not_signed_in", 401))

    def test_a_refused_key_says_what_to_fix(self) -> None:
        with self.assertRaises(voice.VoiceUnavailable) as caught:
            mint(gateway(401))
        self.assertEqual((caught.exception.code, caught.exception.status), ("voice_key_refused", 403))
        self.assertIn("inference scope", caught.exception.message)

    def test_busy_and_other_failures(self) -> None:
        for status, code in ((429, "voice_busy"), (500, "voice_failed")):
            with self.assertRaises(voice.VoiceUnavailable) as caught:
                mint(gateway(status))
            self.assertEqual(caught.exception.code, code)

    def test_http_base_gives_ws(self) -> None:
        self.assertEqual(voice.socket_url("http://127.0.0.1:8080/v1"), "ws://127.0.0.1:8080/v1/realtime")


class RouteTests(unittest.TestCase):
    def setUp(self) -> None:
        from routers.cowork_agent.coworker import coworker_routers
        app = FastAPI()
        for r in coworker_routers:
            app.include_router(r)
        self.client = TestClient(app, base_url="http://127.0.0.1:5002")

    def test_returns_the_session_uncached(self) -> None:
        async def fake():
            return {"url": "wss://x/v1/realtime", "client_secret": "rt_abc", "expires_at": 1}
        with mock.patch.object(voice, "mint_session", fake):
            res = self.client.post("/api/coworker/voice/session")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["client_secret"], "rt_abc")
        self.assertEqual(res.headers["cache-control"], "no-store")

    def test_failures_carry_code_and_status(self) -> None:
        async def fake():
            raise voice.VoiceUnavailable("voice_not_configured", "off", status=503)
        with mock.patch.object(voice, "mint_session", fake):
            res = self.client.post("/api/coworker/voice/session")
        self.assertEqual(res.status_code, 503)
        self.assertIn("voice_not_configured", res.text)

    def test_refuses_another_site(self) -> None:
        res = self.client.post("/api/coworker/voice/session",
                               headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"})
        self.assertEqual(res.status_code, 403)


if __name__ == "__main__":
    unittest.main()
