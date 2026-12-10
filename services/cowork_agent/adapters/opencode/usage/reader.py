"""OpenCode's usage, one source per session: each assistant message is one call at OpenCode's own cost."""

from __future__ import annotations

import os
from pathlib import Path

from services.cowork_agent.adapters.opencode import history
from services.cowork_agent.adapters.opencode.lifecycle.logins import db_path
from services.telemetry.records import Call, Prompt, Record, Session

READ = "keyed"

RUNTIME = {
    "label": "OpenCode", "provider": "opencode", "cost": "reported", "order": 40,
    "config": {
        "vendor": "opencode", "path_default": "~/.local/share/opencode", "path_kind": "dir",
        "path_label": "OpenCode data folder", "collects": ["Sessions, models, tokens and cost"],
        "never": "No prompt text stored",
    },
}


def discover() -> list[str]:
    return [str(db_path())] if db_path().is_file() else []


def stamp(path: str) -> tuple:
    out = []
    for name in (path, f"{path}-wal"):
        try:
            st = os.stat(name)
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((0, 0, 0))
    return tuple(out)


def _number(value: object) -> int:
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _call(session: str, id: str, data: dict) -> Call | None:
    tokens, completed = data.get("tokens"), (data.get("time") or {}).get("completed")
    if not isinstance(tokens, dict) or not completed:
        return None
    cache, model, cost = tokens.get("cache") or {}, data.get("model") or {}, data.get("cost")
    known = isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0
    return Call(session=session, at=history.stamp(completed), id=id, model=str(model.get("id") or "opencode"),
                provider=model.get("providerID"), fresh=_number(tokens.get("input")),
                output=_number(tokens.get("output")) + _number(tokens.get("reasoning")),
                cache_read=_number(cache.get("read")), cache_write=_number(cache.get("write")),
                cost=float(cost) if known else None, stop=data.get("finish"))


def sources(path: str) -> dict[str, int]:
    # OpenCode moves a session's time_updated as each of its messages completes
    with history.connect(Path(path)) as db:
        return dict(db.execute("SELECT id, time_updated FROM session_v2")) if db else {}


def _name(db, id: str, parent: str | None) -> str:
    root, seen = id, {id}
    while parent and parent not in seen:
        root = parent
        seen.add(root)
        row = db.execute("SELECT parent_id FROM session_v2 WHERE id = ?", (root,)).fetchone()
        parent = row[0] if row else None
    return id if root == id else f"{root}/{id}"


def read_source(path: str, key: str) -> list[Record] | None:
    with history.connect(Path(path)) as db:
        row = db and db.execute("SELECT parent_id, directory, title, version FROM session_v2 WHERE id = ?",
                                (key,)).fetchone()
        if row is None:
            return None
        parent, folder, title, version = row
        name = _name(db, key, parent)
        found: list[Record] = [Session(session=name, name=name, project=folder, version=version,
                                       title=title[:80] if title else None)]
        for id, kind, created, blob in db.execute(
                "SELECT id, type, time_created, data FROM session_message"
                " WHERE session_id = ? AND type IN ('user', 'assistant') ORDER BY seq", (key,)):
            if kind == "user":
                found.append(Prompt(session=name, at=history.stamp(created), id=id))
            elif (data := history.decoded(blob)) and (call := _call(name, id, data)):
                found.append(call)
        return found
