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
    "SELECT rowid, time_updated, message_id, ordinal, type, data, time_created FROM session_part"
    " WHERE session_id = ?1 AND (time_updated, rowid) > (?2, ?3) ORDER BY time_updated, rowid LIMIT ?4")
USER_MESSAGES = (
    "SELECT rowid, id, type, time_created, data FROM session_message"
    " WHERE session_id = ?1 AND type = 'user' AND rowid > ?2 ORDER BY rowid LIMIT ?3")


def _offsets_file() -> Path:
    return watcher_state_dir() / "opencode-offsets.json"


def _load() -> dict[str, list[int]]:
    try:
        saved = json.loads(_offsets_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {k: v for k, v in saved.items() if isinstance(v, list) and len(v) == 3 and all(isinstance(n, int) for n in v)}


class Source:
    name = "opencode"

    def __init__(self, offsets=None, *, replay: bool = False) -> None:
        del offsets
        self._offsets = {} if replay else _load()
        self._seen: set[str] = set()
        self._previous: dict[str, str] = {}
        self._emitted: set[str] = set()

    def poll_presence(self):
        return []

    def _new_items(self, indexed: dict) -> list[tuple[str, str, list, list[int]]]:
        found = []
        with history.connect() as db:
            if db is None:
                return found
            for native in indexed:
                row = db.execute("SELECT directory FROM session_v2 WHERE id = ?", (native,)).fetchone()
                if row is None:
                    continue
                cwd, (updated, part, message) = row[0], self._offsets.get(native, [0, 0, 0])
                parts = db.execute(PARTS, (native, updated, part, BATCH)).fetchall()
                messages = db.execute(USER_MESSAGES, (native, message, BATCH)).fetchall()
                entries = []
                for rowid, changed, id, ordinal, kind, blob, created in parts:
                    items = history.row_items(id, ordinal, kind, blob, cwd, history.stamp(created))
                    finished = any(item.type == "tool_result" for item in items)
                    entries += [(created, item) for item in items if item.type != "tool_call" or finished]
                for rowid, id, kind, created, blob in messages:
                    entries += [(created, item) for item in history.message_items(db, (id, kind, created, blob), cwd)]
                cursor = [parts[-1][1], parts[-1][0]] if parts else [updated, part]
                found.append((native, cwd, [item for _, item in sorted(entries, key=lambda e: e[0])],
                              cursor + [messages[-1][0] if messages else message]))
        return found

    def poll_events(self):
        indexed = {row.get("nativeSessionId"): project for project, _, row in iter_sessionslist_rows(self.name)}
        if not indexed:
            return
        try:
            new = self._new_items(indexed)
        except c.RuntimeFailure as failure:
            logger.warning("opencode source: %s", failure)
            return
        for native, cwd, items, cursor in new:
            for item in items:
                yield from self._events(item, native, cwd, indexed[native])
            self._offsets[native] = cursor
        try:
            write_json_atomic(_offsets_file(), self._offsets)
        except OSError as error:
            logger.warning("opencode source: offset save failed: %s", error)

    def _events(self, item: c.TranscriptItem, native: str, cwd: str, project: str):
        if not item.ts or item.id in self._emitted:
            return
        self._emitted.add(item.id)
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
