"""Adopt pre-upgrade observed rows and serve the retained per-session results."""
import logging
import sqlite3
from contextlib import closing

from services.telemetry.project_events import retain, retained
from ..visualizer_source import Source, _fetch_session_models, _load_offsets, _profile_state_dbs

logger = logging.getLogger(__name__)


def groups(source, rows, profile, native, project, model):
    for row in rows:
        events = source._events_from_row(row, hermes_sid=native, project_id=project, session_model=model)
        yield f"{profile}:{row['id']}:{row['timestamp']}", events


def seed(profile, path, native, project, end):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        model = _fetch_session_models(conn, [native]).get(native)
        rows = conn.execute("SELECT id, role, content, tool_calls, timestamp FROM messages "
                            "WHERE session_id=? AND id<=? ORDER BY id", (native, end))
        retain(Source.name, project, native, groups(Source(replay=True), rows, profile, native, project, model))


def observed(rows, *, headline=False):
    found = retained(Source.name, rows, headline=headline)
    missing = {k: r for k, r in rows.items() if r["nativeSessionId"] not in found}
    if missing:
        offsets = _load_offsets(migrate=False)
        for profile, path in _profile_state_dbs():
            for row in missing.values():
                native = row["nativeSessionId"]
                end = offsets.get(f"{profile}:{native}", 0)
                if end > 0:
                    try:
                        seed(profile, path, native, row["_project_id"], end)
                    except (OSError, sqlite3.Error) as exc:
                        logger.warning("Project usage could not read %s: %s", path, exc)
        found.update(retained(Source.name, missing, headline=headline))
    return found.items()
