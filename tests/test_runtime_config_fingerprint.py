"""What OpenCode and grok processes sign in with, as a digest (their
``login_fingerprint``): it moves when a login, key or model server changes,
never on a token refresh, and names no credential. Local files only."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters.grok_build import lifecycle as grok
from services.cowork_agent.adapters.opencode import model_servers
from services.cowork_agent.adapters.opencode.runtime import config_fingerprint, runtime as opencode_runtime

SERVER = {"name": "box", "title": "Box", "base_url": "http://127.0.0.1:9/v1", "models": ["m1"]}
KEY = model_servers.key_env("box")


class Temp(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.dir / "data"),
                                           "QUIRQ_STATE_ROOT": str(self.dir / "state")})
        env.start()
        self.addCleanup(env.stop)


class OpencodeTests(Temp):
    def logins(self, *rows: tuple[str, str]) -> None:
        """OpenCode's credential table, each row (id, value), active."""
        path = self.dir / "data" / "opencode" / "opencode.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, label TEXT, value TEXT, method_id TEXT,"
                   " active INTEGER)")
        db.executemany("INSERT INTO credential VALUES (?, 'anthropic', 'L', ?, 'oauth', 1)", rows)
        db.commit()
        db.close()

    def test_a_key_server_or_login_change_moves_it_and_a_refresh_does_not(self) -> None:
        self.logins(("c1", "token-1"))
        first = config_fingerprint([SERVER], {KEY: "old"})
        self.assertEqual(config_fingerprint([SERVER], {KEY: "old"}), first)
        self.assertNotEqual(config_fingerprint([SERVER], {KEY: "new"}), first)
        self.assertNotEqual(config_fingerprint([{**SERVER, "base_url": "http://127.0.0.1:8/v1"}], {KEY: "old"}), first)
        self.logins(("c1", "token-2"))                        # the same login, its token refreshed
        self.assertEqual(config_fingerprint([SERVER], {KEY: "old"}), first)
        self.logins(("c2", "token-3"))                        # signed in again
        self.assertNotEqual(config_fingerprint([SERVER], {KEY: "old"}), first)
        self.assertNotIn("old", first)

    def test_no_login_database_is_no_login_and_an_unreadable_one_raises(self) -> None:
        self.assertEqual(config_fingerprint([], {}), config_fingerprint([], {}))
        path = self.dir / "data" / "opencode" / "opencode.db"
        path.parent.mkdir(parents=True)
        path.write_text("not a database")
        with self.assertRaises(OSError):
            config_fingerprint([], {})

    def test_the_runtime_reads_the_saved_servers_and_keys(self) -> None:
        rt = opencode_runtime()
        model_servers._write([SERVER], {KEY: "old"})
        before = rt.login_fingerprint()
        model_servers._write([SERVER], {KEY: "new"})          # the key is saved again in Settings
        self.assertNotEqual(rt.login_fingerprint(), before)


class GrokTests(Temp):
    def env(self, **extra: str) -> dict:
        return {"GROK_HOME": str(self.dir), **extra}

    def write(self, logins: dict) -> None:
        (self.dir / "auth.json").write_text(json.dumps(logins))

    def test_a_new_login_or_key_moves_it_and_a_refresh_does_not(self) -> None:
        self.write({"https://auth.x.ai::c": {"email": "a@example.test", "access_token": "t1", "expires_at": "x"}})
        first = grok.login_fingerprint(self.env())
        self.write({"https://auth.x.ai::c": {"email": "a@example.test", "access_token": "t2", "expires_at": "y"}})
        self.assertEqual(grok.login_fingerprint(self.env()), first)
        self.write({"https://auth.x.ai::c": {"email": "b@example.test", "access_token": "t3"}})
        self.assertNotEqual(grok.login_fingerprint(self.env()), first)
        self.assertNotEqual(grok.login_fingerprint(self.env(XAI_API_KEY="k")), grok.login_fingerprint(self.env()))

    def test_signing_out_moves_it(self) -> None:
        self.write({"a": {"email": "a@example.test"}})
        signed_in = grok.login_fingerprint(self.env())
        (self.dir / "auth.json").unlink()
        self.assertNotEqual(grok.login_fingerprint(self.env()), signed_in)


if __name__ == "__main__":
    unittest.main()
