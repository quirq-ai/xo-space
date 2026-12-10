"""Each runtime's signed-in email, read from its own files: only for the CLI's own login, never with a key over it."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters.antigravity import lifecycle as agy_lifecycle
from services.cowork_agent.adapters.antigravity.lifecycle import login as agy
from services.cowork_agent.adapters.claude_code import lifecycle as claude_lifecycle
from services.cowork_agent.adapters.claude_code.lifecycle import login as claude
from services.cowork_agent.adapters.codex import lifecycle as codex_lifecycle
from services.cowork_agent.adapters.codex.lifecycle import login as codex
from services.cowork_agent.adapters.grok_build import lifecycle as grok

EMAIL = "person@example.test"


def _jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{body}.sig"


class Temp(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, data: object) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path


class ClaudeTest(Temp):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir)})
        patch.start()
        self.addCleanup(patch.stop)
        for var in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
            os.environ.pop(var, None)

    def login(self, uuid: str | None = "u1", config_uuid: str = "u1") -> None:
        oauth = {"refreshToken": "r", "accessToken": "a", **({"accountUuid": uuid} if uuid else {})}
        self.write(".credentials.json", {"claudeAiOauth": oauth})
        self.write(".claude.json", {"oauthAccount": {"emailAddress": EMAIL, "accountUuid": config_uuid}})

    def test_the_native_login_says_its_email(self) -> None:
        self.login()
        self.assertEqual(claude.signed_in_email(), EMAIL)
        self.assertIs(claude_lifecycle.SPEC.email, claude.signed_in_email)

    def test_an_older_credentials_file_without_a_uuid_still_says_it(self) -> None:
        self.login(uuid=None)
        self.assertEqual(claude.signed_in_email(), EMAIL)

    def test_no_native_login_says_nothing(self) -> None:
        self.write(".claude.json", {"oauthAccount": {"emailAddress": EMAIL, "accountUuid": "u1"}})
        self.assertIsNone(claude.signed_in_email())          # a token variable logs it in: the file's email is stale

    def test_a_config_of_another_account_says_nothing(self) -> None:
        self.login(uuid="u1", config_uuid="u2")
        self.assertIsNone(claude.signed_in_email())

    def test_a_cloud_provider_says_nothing(self) -> None:
        self.login()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_USE_BEDROCK": "1"}):
            self.assertIsNone(claude.signed_in_email())

    def test_a_broken_config_says_nothing(self) -> None:
        self.login()
        self.write(".claude.json", "{not json")
        self.assertIsNone(claude.signed_in_email())

    def test_a_config_without_an_account_object_says_nothing(self) -> None:
        self.login()                                          # the credentials file has an accountUuid
        for config in ({}, {"oauthAccount": "x"}, []):
            with self.subTest(config=config):
                self.write(".claude.json", config)
                self.assertIsNone(claude.signed_in_email())


class CodexTest(Temp):
    def auth(self, **extra) -> None:
        self.write("auth.json", {"auth_mode": "chatgpt", **extra,
                                 "tokens": {"id_token": _jwt({"email": EMAIL}), "access_token": "a", "refresh_token": "r"}})

    def test_the_chatgpt_login_says_its_email(self) -> None:
        self.auth()
        self.assertEqual(codex.signed_in_email(self.dir, {}), EMAIL)

    def test_an_api_key_login_says_nothing(self) -> None:
        self.auth(auth_mode="apikey", OPENAI_API_KEY="k")
        self.assertIsNone(codex.signed_in_email(self.dir, {}))

    def test_a_key_variable_without_a_login_file_says_nothing(self) -> None:
        self.assertIsNone(codex.signed_in_email(self.dir, {"OPENAI_API_KEY": "k"}))

    def test_a_config_that_forces_api_login_says_nothing(self) -> None:
        self.auth()
        self.write("config.toml", 'model = "x"\nforced_login_method = "api"\n')
        self.assertIsNone(codex.signed_in_email(self.dir, {}))   # codex logs a ChatGPT login out at start
        self.write("config.toml", 'forced_login_method = "chatgpt"\n')
        self.assertEqual(codex.signed_in_email(self.dir, {}), EMAIL)
        self.write("config.toml", "not = [toml")
        self.assertEqual(codex.signed_in_email(self.dir, {}), EMAIL)

    def test_the_spec_reads_it(self) -> None:
        self.auth()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.dir)}):
            self.assertEqual(codex_lifecycle.SPEC.email(), EMAIL)


class AgyTest(Temp):
    def env(self, **extra) -> dict:
        return {"HOME": str(self.dir), **extra}

    def test_the_token_file_says_its_email(self) -> None:
        self.write(".gemini/antigravity-cli/antigravity-oauth-token",
                   {"auth_method": "oauth", "id_token_email": EMAIL, "token": {"refresh_token": "r"}})
        self.assertEqual(agy.signed_in_email(self.env()), EMAIL)
        self.assertIs(agy_lifecycle.SPEC.email, agy.signed_in_email)

    def test_a_key_login_says_nothing(self) -> None:
        self.write(".gemini/antigravity-cli/antigravity-oauth-token", {"id_token_email": EMAIL})
        self.assertIsNone(agy.signed_in_email(self.env(AGY_ADC_AUTH="1")))

    def test_no_token_file_says_nothing(self) -> None:
        self.assertIsNone(agy.signed_in_email(self.env()))


class GrokTest(Temp):
    def env(self) -> dict:
        return {"GROK_HOME": str(self.dir)}

    def entry(self, email: str, days: int = 1) -> dict:
        return {"email": email, "expires_at": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()}

    def test_one_login_says_its_email(self) -> None:
        self.write("auth.json", {"https://auth.x.ai::c": self.entry(EMAIL)})
        self.assertEqual(grok.signed_in_email(self.env()), EMAIL)
        self.assertIs(grok.SPEC.email, grok.signed_in_email)

    def test_two_people_say_nothing(self) -> None:
        self.write("auth.json", {"a": self.entry(EMAIL), "b": self.entry("other@example.test")})
        self.assertIsNone(grok.signed_in_email(self.env()))

    def test_a_lapsed_login_says_nothing(self) -> None:
        self.write("auth.json", {"a": self.entry(EMAIL, days=-1)})
        self.assertIsNone(grok.signed_in_email(self.env()))       # the CLI may be on XAI_API_KEY now

    def test_no_login_file_says_nothing(self) -> None:
        self.assertIsNone(grok.signed_in_email(self.env()))


if __name__ == "__main__":
    unittest.main()
