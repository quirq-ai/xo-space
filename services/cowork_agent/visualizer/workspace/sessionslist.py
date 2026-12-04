"""
``~/.quirq/cache/sessions/sessionslist.json`` — union of every project's
adapter-written session index.
"""

from __future__ import annotations

from collections.abc import Sequence
from threading import Lock
from time import monotonic

from services.cowork_agent import scopes
from services.cowork_agent.engine import sessions_io as session_index
from services.cowork_agent.project_layout import workspace_sessions_dir, xo_projects_root
from services.cowork_agent.visualizer.atomic_write import ChangeGate
from services.cowork_agent.visualizer.workspace_index import list_project_ids
from services.storage.reader import merge_sessionslist


_gate = ChangeGate()
_lock = Lock()
_usage_root = None
_usage_at = 0.0
_usage_rows: dict[str, dict] = {}


def _collect(project_ids, merged=None) -> dict[str, dict]:
    """Read each shard once for both the watcher union and usage session links."""
    links = {}
    for pid in project_ids:
        rows = session_index.read_session_index(pid)
        if merged is not None:
            merged.update(rows)
        counts = scopes.resolve_scope("xo-projects-visualizer", pid).saved_session_counts() if rows else None
        links[pid] = {key: {**row, "_project_id": pid} for key, row in merge_sessionslist(rows, counts).items()}
    return links


def usage_rows(project_id: str | None = None) -> dict[str, dict]:
    """Read the watcher's latest session links. Lazily recover if it is stopped."""
    global _usage_rows, _usage_root, _usage_at
    root = (xo_projects_root(), workspace_sessions_dir())
    with _lock:
        if root != _usage_root or monotonic() - _usage_at > 30:
            _usage_rows = _collect(list_project_ids())
            _usage_root, _usage_at = root, monotonic()
        rows = _usage_rows
    if project_id is None:
        return {key: row for project in rows.values() for key, row in project.items()}
    return rows.get(project_id, {})


def reset_caches() -> None:
    """Drop the write-on-change baseline. For tests, and for a root switch."""
    _gate.reset()
    global _usage_root
    with _lock:
        _usage_root = None


def apply(project_ids: Sequence[str] | None = None) -> bool:
    """Rebuild the union. Returns ``True`` iff the file changed (T26)."""
    merged: dict[str, dict] = {}
    # Sessions started with no project chosen are indexed at the Space level
    # (``~/.quirq/sessions/``), not under any project, so ``list_project_ids``
    # never reaches them.
    merged.update(session_index.read_root_session_index())
    global _usage_rows, _usage_root, _usage_at
    root = (xo_projects_root(), workspace_sessions_dir())
    links = _collect(project_ids if project_ids is not None else list_project_ids(), merged)
    with _lock:
        _usage_rows, _usage_root, _usage_at = links, root, monotonic()
    # sessionslist.json has no top-level wrapper — it's the flat map, and no
    # field in it is volatile, so the comparison excludes nothing (T26).
    return _gate.publish(workspace_sessions_dir() / "sessionslist.json", merged, ())
