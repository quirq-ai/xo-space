"""Activity feed from OpenCode's database: polls new parts and user messages past a persisted rowid."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.project_layout import xo_projects_root
from services.cowork_agent.visualizer.discovery import iter_sessionslist_rows
from services.cowork_agent.visualizer.ingest.events import FileTouched, MessageObserved, SessionFirstSeen, ToolUseObserved
from services.cowork_agent.visualizer.state import watcher_state_dir
from services.storage.atomic_write import write_json_atomic

from . import history

logger = logging.getLogger(__name__)

BATCH = 500
PARTS = (
    "SELECT p.rowid, p.session_id, p.message_id, p.ordinal, p.type, p.data, p.time_created, s.directory"
    " FROM session_part p JOIN session_v2 s ON s.id = p.session_id WHERE p.rowid > ? ORDER BY p.rowid LIMIT ?")
USER_MESSAGES = (
    "SELECT m.rowid, m.session_id, m.id, m.type, m.time_created, m.data, s.directory"
    " FROM session_message m JOIN session_v2 s ON s.id = m.session_id"
    " WHERE m.type = 'user' AND m.rowid > ? ORDER BY m.rowid LIMIT ?")


def _offsets_file() -> Path:
    return watcher_state_dir() / "opencode-offsets.json"


def _load() -> dict[str, int]:
    try:
        saved = json.loads(_offsets_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: saved[key] for key in ("parts", "messages") if isinstance(saved, dict) and isinstance(saved.get(key), int)}


class Source:
    name = "opencode"

    def __init__(self, offsets=None, *, replay: bool = False) -> None:
        del offsets
        self._offsets = {} if replay else _load()
        self._seen: set[str] = set()
        self._previous: dict[str, str] = {}

    def poll_presence(self):
        return []

    def _new_items(self, indexed: dict) -> list[tuple[int, str, str, c.TranscriptItem]]:
        found = []
        with history.connect() as db:
            if db is None:
                return found
            parts = db.execute(PARTS, (self._offsets.get("parts", 0), BATCH)).fetchall()
            messages = db.execute(USER_MESSAGES, (self._offsets.get("messages", 0), BATCH)).fetchall()
            for rowid, session, message, ordinal, kind, blob, created, cwd in parts:
                for item in history.row_items(message, ordinal, kind, blob, cwd, history.stamp(created)):
                    found.append((created, session, cwd, item))
            for rowid, session, id, kind, created, blob, cwd in messages:
                for item in history.message_items(db, (id, kind, created, blob), cwd):
                    found.append((created, session, cwd, item))
        if parts:
            self._offsets["parts"] = parts[-1][0]
        if messages:
            self._offsets["messages"] = messages[-1][0]
        return sorted((entry for entry in found if entry[1] in indexed), key=lambda entry: entry[0])

    def poll_events(self):
        indexed = {row.get("nativeSessionId"): project for project, _, row in iter_sessionslist_rows(self.name)}
        if not indexed:
            return
        before = dict(self._offsets)
        try:
            new = self._new_items(indexed)
        except c.RuntimeFailure as failure:
            logger.warning("opencode source: %s", failure)
            return
        for _, native, cwd, item in new:
            if not item.ts:
                continue
            project = indexed[native]
            envelope = dict(ts=item.ts, native_session_id=native, runtime=self.name, project_id=project)
            if native not in self._seen:
                self._seen.add(native)
                yield SessionFirstSeen(**envelope, cwd=cwd)
            if item.type in ("input", "text"):
                if self._previous.get(native) != item.type:
                    yield MessageObserved(**envelope, role="user" if item.type == "input" else "assistant")
            elif item.type == "tool_call" and item.tool:
                yield ToolUseObserved(**envelope, tool=item.tool)
                if item.kind in ("edit_file", "create_file") and item.target and Path(cwd).is_absolute():
                    target = (Path(cwd) / item.target).resolve()
                    root = (xo_projects_root() / project).resolve()
                    if target.is_relative_to(root):
                        yield FileTouched(**envelope, relative_path=target.relative_to(root).as_posix(),
                                          created=item.kind == "create_file")
            self._previous[native] = item.type
        if self._offsets != before:
            write_json_atomic(_offsets_file(), self._offsets)
