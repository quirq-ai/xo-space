"""OpenCode's rows in the Sessions view: title and created time from its database, and a directory change."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.engine import sessions_io
from services.cowork_agent.visualizer.workspace import sessionslist as workspace_sessionslist

KEY = "opencode:demo:storm:cse_1"
NATIVE = "ses_d99cb2df6ffejLbVdviY9mMwrP"


class OpencodeSessionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        for name in ("state", "projects", "data/opencode", "projects/demo/.xo"):
            (base / name).mkdir(parents=True, exist_ok=True)
        (base / "projects/demo/.xo/project.json").write_text(json.dumps({"name": "demo"}))
        db = sqlite3.connect(base / "data/opencode/opencode.db")
        db.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_created INTEGER)")
        db.execute("INSERT INTO session_v2 VALUES (?, 'Echo shell command test', 1797011067431)", (NATIVE,))
        db.commit()
        db.close()
        env = patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(base / "state"), "XO_PROJECTS_ROOT": str(base / "projects"),
                                      "XDG_DATA_HOME": str(base / "data"), "AGENT_NAME": "opencode"})
        env.start()
        self.addCleanup(env.stop)
        workspace_sessionslist.reset_caches()
        row = {"sessionId": NATIVE, "nativeSessionId": NATIVE, "directory": "/old", "backend": "opencode",
               "updatedAt": 1_797_011_100_000}
        self.assertTrue(sessions_io.write_session_row("demo", KEY, row))
        self.sessions = try_load_capability("sessions", agent="opencode")

    def test_a_row_has_opencode_s_title_and_created_time(self):
        self.assertTrue(hasattr(self.sessions, "enrich_project_session"), "OpenCode rows read 'Untitled Session'")
        created, title, agent = self.sessions.enrich_project_session({"nativeSessionId": NATIVE}, KEY, "demo")
        self.assertEqual((created[:19], title, agent), ("2026-12-11T17:44:27", "Echo shell command test", "demo"))
        self.assertEqual(self.sessions.enrich_project_session({"nativeSessionId": "ses_gone"}, KEY, "demo"),
                         (None, None, "demo"))

    def test_a_directory_change_is_kept_in_xo_s_index_for_opencode_rows_only(self):
        self.assertTrue(hasattr(self.sessions, "set_session_directory"), "PATCH /api/sessions/{id} answers 404")
        self.assertEqual(self.sessions.set_session_directory(NATIVE, "/new"),
                         {"ok": True, "session_id": NATIVE, "directory": "/new"})
        row = sessions_io.read_session_index("demo")[KEY]
        self.assertEqual((row["directory"], row["directoryHistory"][-1]["directory"]), ("/new", "/new"))
        self.assertIsNone(self.sessions.set_session_directory("ses_unknown", "/x"))
