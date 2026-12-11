import contextlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from services.cowork_agent.acp.observations import Observations
from services.cowork_agent.adapters.contract import RuntimeFailure
from services.cowork_agent.engine import sessions_io

from . import history
from .lifecycle.logins import db_path

USES_PROJECT_SESSIONS = True
_BACKEND = "opencode"


class _DbObservations(Observations):
    def resolve_native_file(self, meta, session_id):
        return db_path() if history.exists(meta.get("nativeSessionId") or session_id) else None

    def _items(self, session_id, path: Path):
        after = None
        while True:
            page = history.page(session_id, after=after, limit=256)
            yield from page.items
            after = page.next
            if after is None:
                return


observations = _DbObservations(history)
owns_session = observations.owns_session
resolve_native_file = observations.resolve_native_file
get_messages = observations.get_messages


def enrich_project_session(meta: dict, key: str, default_agent: str):
    # (time_created, title, agent) from OpenCode's own session record, read-only; None keeps the caller's default
    native = (meta or {}).get("nativeSessionId") or ""
    row = None
    if native:
        with contextlib.suppress(RuntimeFailure, sqlite3.Error), history.connect() as db:
            row = db and db.execute("SELECT time_created, title FROM session_v2 WHERE id = ?", (native,)).fetchone()
    return (history.stamp(row[0]), row[1] or None, default_agent) if row else (None, None, default_agent)


def set_session_directory(session_id: str, directory: str) -> dict | None:
    # kept in XO's own session index, as the other runtimes do; OpenCode's database is never written
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for project_id, _folder, index in sessions_io.iter_project_session_indexes():
        for key, meta in index.items():
            if meta.get("sessionId") != session_id or meta.get("backend") != _BACKEND:
                continue
            history_rows = [*(meta.get("directoryHistory") or []), {"directory": directory, "selectedAt": now_ms}]
            row = {**meta, "directory": directory, "updatedAt": now_ms, "directoryHistory": history_rows[-200:]}
            if sessions_io.write_session_row(project_id, key, row):
                return {"ok": True, "session_id": session_id, "directory": directory}
    return None
