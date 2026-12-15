"""OpenCode's sessions, runs and transcripts, read from its own database without ever writing to it."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode.lifecycle.logins import db_path, read_only_uri
from services.cowork_agent.adapters.opencode.runtime import tools
from services.timestamps import iso

TITLE_MAX = 80
RESULT_STATUS = {"completed": "ok", "error": "error"}
TURN_STARTS = ("user", "idle")      # a turn's steps follow its prompt, or the previous turn's end


@contextmanager
def connect(path: Path | None = None) -> Iterator[sqlite3.Connection | None]:
    path = path or db_path()
    if not path.exists():
        yield None
        return
    db = None
    try:
        db = sqlite3.connect(read_only_uri(path), uri=True, timeout=0.2)
        yield db
    except sqlite3.Error as error:
        busy = "locked" in str(error) or "busy" in str(error)
        raise c.RuntimeFailure("protocol", f"OpenCode's history is unavailable: {error}", retryable=busy) from error
    finally:
        if db:
            db.close()


def stamp(millis: int | None) -> str | None:
    return iso(datetime.fromtimestamp(millis / 1000, timezone.utc)) if millis else None


def exists(native_id: str) -> bool:
    with connect() as db:
        return bool(db and db.execute("SELECT 1 FROM session_v2 WHERE id = ?", (native_id,)).fetchone())


def sessions(*, cwd: str | None, limit: int) -> list[c.SessionInfo]:
    with connect() as db:
        if db is None:
            return []
        rows = db.execute("SELECT id, directory, title, time_updated FROM session_v2 WHERE parent_id IS NULL"
                          " AND (?1 IS NULL OR directory = ?1) ORDER BY time_updated DESC, id LIMIT ?2", (cwd, limit))
        return [c.SessionInfo(native_id=id, cwd=folder, title=title, updated_at=stamp(updated))
                for id, folder, title, updated in rows]


def runs(native_id: str) -> list[c.RunInfo]:
    with connect() as db:
        if db is None:
            return []
        rows = db.execute(
            "WITH RECURSIVE tree(id, parent_id, title, agent, depth, created) AS ("
            " SELECT id, parent_id, title, agent, 1, time_created FROM session_v2 WHERE parent_id = ?"
            " UNION ALL SELECT s.id, s.parent_id, s.title, s.agent, tree.depth + 1, s.time_created"
            " FROM session_v2 s JOIN tree ON s.parent_id = tree.id)"
            " SELECT id, parent_id, title, agent, depth FROM tree ORDER BY depth, created, id", (native_id,))
        return [c.RunInfo(run_id=id, parent_run_id=parent if depth > 1 else None, spawn_call_id=None, kind="subagent",
                          agent_type=agent, title=(title or "Subagent")[:TITLE_MAX], background=True, depth=depth)
                for id, parent, title, agent, depth in rows]


def last_seq(native_id: str, kinds: tuple[str, ...] = (), before: int | None = None) -> int:
    # the session's latest message, or its latest of these kinds (before a seq); -1 for none
    only = f" AND type IN ({', '.join('?' * len(kinds))})" if kinds else ""
    upto = " AND seq < ?" if before is not None else ""
    with connect() as db:
        found = db and db.execute(f"SELECT max(seq) FROM session_message WHERE session_id = ?{only}{upto}",
                                  (native_id, *kinds, *(() if before is None else (before,)))).fetchone()[0]
    return found if isinstance(found, int) else -1


def seq_of(native_id: str, message_id: str) -> int | None:
    with connect() as db:
        row = db and db.execute("SELECT seq FROM session_message WHERE session_id = ? AND id = ?",
                                (native_id, message_id)).fetchone()
    return row[0] if row and isinstance(row[0], int) else None


def spent(native_id: str, after_seq: int) -> c.TokenUsage | None:
    # the tokens of the session's finished steps after a message: each step is one assistant message
    with connect() as db:
        rows = db.execute("SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant' AND seq > ?"
                          " ORDER BY seq", (native_id, after_seq)).fetchall() if db else []
    steps = [data for (blob,) in rows if (data := decoded(blob)) and isinstance(data.get("tokens"), dict)
             and isinstance(data.get("time"), dict) and data["time"].get("completed")]
    if not steps:
        return None
    def count(value):
        return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
    def total(*path):
        def at(step):
            value = step["tokens"]
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            return count(value)
        return sum(at(step) for step in steps)
    costs = [step["cost"] for step in steps if isinstance(step.get("cost"), (int, float)) and not isinstance(step.get("cost"), bool)]
    return c.TokenUsage(input=total("input"), output=total("output"), reasoning=total("reasoning"),
                        cache_read=total("cache", "read"), cache_write=total("cache", "write"),
                        cost_usd=sum(costs) if costs else None)


def _seq_after(native_id: str, after: str | None) -> int:
    if after is None:
        return 0
    owner, _, row = after.rpartition(":")
    if owner != native_id or not (row.isascii() and row.isdigit()):
        raise c.RuntimeFailure("protocol", "Invalid transcript cursor")
    return int(row)


def _tool_target(kind: str, args: dict[str, Any], cwd: str) -> str | None:
    return tools.target(kind, args, cwd)[0] or tools.first(args, ("command", "url", "query"))


def _tool_items(part: dict[str, Any], key: str, cwd: str, ts: str | None) -> list[c.TranscriptItem]:
    state = part.get("state") or {}
    args = state.get("input") if isinstance(state.get("input"), dict) else {}
    name = part.get("name") or "tool"
    kind = tools.kind_of(name)
    call = c.TranscriptItem(id=key, type="tool_call", ts=ts, call_id=part.get("id"), tool=name, kind=kind,
                            title=args.get("description") or name, target=_tool_target(kind, args, cwd))
    status = RESULT_STATUS.get(state.get("status"))
    if status is None:
        return [call]
    output = (state.get("error") or {}).get("message", "") if status == "error" else "".join(
        piece.get("text", "") for piece in state.get("content") or [])
    return [call, c.TranscriptItem(id=f"{key}:result", type="tool_result", ts=ts, call_id=part.get("id"),
                                   status=status, text=output)]


def decoded(blob: str) -> dict[str, Any] | None:
    try:
        body = json.loads(blob)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _other(key: str, ts: str | None, name: str) -> list[c.TranscriptItem]:
    return [c.TranscriptItem(id=key, type="other", ts=ts, text=name)]


def _part_items(part: dict[str, Any], key: str, cwd: str, ts: str | None) -> list[c.TranscriptItem]:
    match part.get("type"):
        case "text":
            return [c.TranscriptItem(id=key, type="text", ts=ts, text=part.get("text", ""))]
        case "reasoning":
            return [c.TranscriptItem(id=key, type="thinking", ts=ts, text=part.get("text", ""))]
        case "tool":
            return _tool_items(part, key, cwd, ts)
    return _other(key, ts, str(part.get("type")))


def row_items(message_id: str, ordinal: int, type: str, blob: str, cwd: str, ts: str | None) -> list[c.TranscriptItem]:
    key = f"{message_id}:{ordinal}"
    part = decoded(blob)
    return _part_items(part, key, cwd, ts) if part is not None else _other(key, ts, type)


def message_items(db: sqlite3.Connection, message: tuple, cwd: str) -> list[c.TranscriptItem]:
    id, kind, created, data = message
    ts = stamp(created)
    if kind == "idle":
        return []
    body = decoded(data)
    if kind == "user" and body is not None:
        return [c.TranscriptItem(id=id, type="input", ts=ts, text=body.get("text", ""))]
    if kind != "assistant" or body is None:
        return _other(id, ts, kind)
    items: list[c.TranscriptItem] = []
    for ordinal, type, blob in db.execute("SELECT ordinal, type, data FROM session_part WHERE message_id = ?"
                                          " ORDER BY ordinal", (id,)).fetchall():
        items += row_items(id, ordinal, type, blob, cwd, ts)
    return items


def page(native_id: str, *, after: str | None, limit: int) -> c.TranscriptPage:
    start = _seq_after(native_id, after)
    with connect() as db:
        session = db and db.execute("SELECT directory FROM session_v2 WHERE id = ?", (native_id,)).fetchone()
        if not session:
            raise c.RuntimeFailure("session_not_found", "Native session unavailable")
        messages = db.execute("SELECT seq, id, type, time_created, data FROM session_message"
                              " WHERE session_id = ? AND seq > ? ORDER BY seq", (native_id, start))
        items: list[c.TranscriptItem] = []
        for seq, *message in messages:
            items += message_items(db, tuple(message), session[0])
            if len(items) >= limit:
                return c.TranscriptPage(items=tuple(items), next=f"{native_id}:{seq}" if messages.fetchone() else None)
        return c.TranscriptPage(items=tuple(items))
