"""A schema-faithful opencode.db (v2.5.0 columns) with fixture rows."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE session_v2 (id text PRIMARY KEY, project_id text NOT NULL, workspace_id text, parent_id text,
  fork_session_id text, fork_boundary text, slug text NOT NULL, directory text NOT NULL, path text, title text,
  version text NOT NULL, share_url text, summary_additions integer, summary_deletions integer, summary_files integer,
  summary_diffs text, metadata text, cost real DEFAULT 0 NOT NULL, tokens_input integer DEFAULT 0 NOT NULL,
  tokens_output integer DEFAULT 0 NOT NULL, tokens_reasoning integer DEFAULT 0 NOT NULL,
  tokens_cache_read integer DEFAULT 0 NOT NULL, tokens_cache_write integer DEFAULT 0 NOT NULL, revert text,
  permission text, agent text, model text, time_created integer NOT NULL, time_updated integer NOT NULL,
  time_busy integer, time_idle integer, time_viewed integer, idle_outcome text, time_compacting integer,
  time_archived integer, time_suspended integer, resume_attempts integer DEFAULT 0 NOT NULL);
CREATE INDEX session_v2_parent_time_updated_idx ON session_v2 (parent_id, time_updated);
CREATE TABLE session_message (id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, seq integer NOT NULL,
  time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL);
CREATE UNIQUE INDEX session_message_session_seq_idx ON session_message (session_id, seq);
CREATE TABLE session_part (message_id text NOT NULL, session_id text NOT NULL, ordinal integer NOT NULL,
  type text NOT NULL, call_id text, time_created integer NOT NULL, time_updated integer NOT NULL, data text NOT NULL,
  PRIMARY KEY (message_id, ordinal));
CREATE INDEX session_part_session_message_idx ON session_part (session_id, message_id, ordinal);
CREATE TABLE credential (id text PRIMARY KEY, integration_id text, method_id text, label text, value text, active integer);
"""
T0 = 1_796_876_300_000
ROOT, CHILD = "ses_root", "ses_child"


def path_in(home: Path) -> Path:
    return home / "opencode" / "opencode.db"


def create(home: Path) -> sqlite3.Connection:
    path = path_in(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def add_session(db: sqlite3.Connection, id: str, *, parent: str | None = None, directory: str = "/work",
                title: str | None = None, updated: int = T0) -> None:
    db.execute("INSERT INTO session_v2 (id, project_id, parent_id, slug, directory, title, version, time_created,"
               " time_updated) VALUES (?, 'prj', ?, 'slug', ?, ?, '2.5.0', ?, ?)", (id, parent, directory, title, updated, updated))


def add_message(db: sqlite3.Connection, session: str, id: str, kind: str, seq: int, data: dict, parts=()) -> None:
    db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)", (id, session, kind, seq, T0 + seq, T0 + seq, json.dumps(data)))
    for ordinal, part in enumerate(parts):
        call = part.get("id") if part["type"] == "tool" else None
        db.execute("INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (id, session, ordinal, part["type"], call, T0 + seq, T0 + seq, json.dumps(part)))


def tool_part(call: str, name: str, status: str, input: dict, output: str = "", error: str = "") -> dict:
    state = {"status": status, "input": input}
    if status == "completed":
        state["content"] = [{"type": "text", "text": output}]
    if status == "error":
        state["error"] = {"type": "tool.execution", "message": error}
    return {"type": "tool", "id": call, "name": name, "executed": False, "state": state, "time": {"created": T0}}


def write_session(home: Path, *, with_child: bool) -> tuple[str, str]:
    db = create(home)
    add_session(db, ROOT, title="Fix the build")
    add_message(db, ROOT, "msg_1", "user", 1, {"time": {"created": T0}, "text": "run it", "files": []})
    add_message(db, ROOT, "msg_2", "assistant", 2, {"time": {"created": T0, "completed": T0 + 1}, "agent": "build", "content": []}, [
        {"type": "reasoning", "text": "thinking about it"},
        tool_part("call_1", "shell", "completed", {"command": "echo hi", "description": "Say hi"}, "hi\n"),
        tool_part("call_2", "read", "error", {"filePath": "/nope"}, error="not found"),
        {"type": "text", "text": "all done"},
        {"type": "step-finish", "reason": "stop"}])
    add_message(db, ROOT, "msg_3", "idle", 3, {"time": {"created": T0}, "outcome": "succeeded"})
    child = ""
    if with_child:
        child = CHILD
        add_session(db, CHILD, parent=ROOT, title="child task", updated=T0 + 5)
        add_message(db, CHILD, "msg_c1", "user", 1, {"time": {"created": T0}, "text": "do the child task"})
    db.commit()
    db.close()
    return ROOT, child
