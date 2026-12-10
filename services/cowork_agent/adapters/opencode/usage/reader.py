"""OpenCode's usage, read whole from its database: each assistant message is one model call with OpenCode's own cost."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from services.cowork_agent.adapters.opencode import history
from services.cowork_agent.adapters.opencode.lifecycle.logins import db_path
from services.telemetry.records import Call, Prompt, Session

READ = "whole"

RUNTIME = {
    "label": "OpenCode", "provider": "opencode", "cost": "reported", "order": 40,
    "config": {
        "vendor": "opencode", "path_default": "~/.local/share/opencode", "path_kind": "dir",
        "path_label": "OpenCode data folder", "collects": ["Sessions, models, tokens and cost"],
        "never": "No prompt text stored",
    },
}


def source_identity(path: str) -> str:
    return "opencode"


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


def read_whole(path: str) -> Iterator:
    with history.connect(Path(path)) as db:
        if db is None:
            return
        parents = {id: parent for id, parent in db.execute("SELECT id, parent_id FROM session_v2")}

        def name(id: str) -> str:
            root, seen = id, {id}
            while parents.get(root) and parents[root] not in seen:
                root = parents[root]
                seen.add(root)
            return id if root == id else f"{root}/{id}"

        for id, folder, title, version in db.execute("SELECT id, directory, title, version FROM session_v2"):
            yield Session(session=name(id), name=name(id), project=folder, version=version,
                          title=title[:80] if title else None)
        for id, session, kind, created, blob in db.execute(
                "SELECT id, session_id, type, time_created, data FROM session_message"
                " WHERE type IN ('user', 'assistant') ORDER BY session_id, seq"):
            if kind == "user":
                yield Prompt(session=name(session), at=history.stamp(created), id=id)
            elif (data := history.decoded(blob)) and (call := _call(name(session), id, data)):
                yield call
