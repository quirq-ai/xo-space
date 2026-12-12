"""Activity feed from OpenCode's database: new parts and user messages past each session's cursor."""

from __future__ import annotations

import json
import logging

from services.cowork_agent.acp.history import ActivitySource
from services.cowork_agent.adapters.opencode.lifecycle.logins import db_path, stamp
from services.cowork_agent.visualizer.state import watcher_state_dir

from . import history

logger = logging.getLogger(__name__)

BATCH = 500
PARTS = (
    "SELECT rowid, time_updated, message_id, ordinal, type, data, time_created FROM session_part"
    " WHERE session_id = ?1 AND (time_updated, rowid) > (?2, ?3) ORDER BY time_updated, rowid LIMIT ?4")
USER_MESSAGES = (
    "SELECT rowid, id, type, time_created, data FROM session_message"
    " WHERE session_id = ?1 AND type = 'user' AND rowid > ?2 ORDER BY rowid LIMIT ?3")


def _old_cursors_file():
    return watcher_state_dir() / "opencode-offsets.json"


def _valid(cursor):
    return isinstance(cursor, list) and len(cursor) == 3 and all(type(n) is int for n in cursor)


class Source(ActivitySource):
    name = "opencode"

    def __init__(self, offsets=None) -> None:
        super().__init__(offsets)
        self._adopt_old_cursors()

    def _adopt_old_cursors(self):
        # once: the cursors this source kept in its own file move into the shared store, so nothing replays
        old = _old_cursors_file()
        try:
            saved = json.loads(old.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for native, cursor in (saved.items() if isinstance(saved, dict) else ()):
            if _valid(cursor) and self.offsets.cursor(f"{self.name}/{native}") is None:
                self.offsets.move(f"{self.name}/{native}", cursor)
        try:
            self.offsets.flush()
            old.replace(old.with_name(old.name + ".moved"))     # kept, so a rollback can put it back
        except OSError as error:
            logger.warning("opencode source: old cursors not moved: %s", error)

    def stamp(self):
        return stamp(db_path())

    def changes(self, cursors):
        with history.connect() as db:
            if db is None:
                return
            for native, cursor in cursors.items():
                row = db.execute("SELECT directory FROM session_v2 WHERE id = ?", (native,)).fetchone()
                if row:
                    yield native, self._page(db, native, row[0], cursor)

    def _page(self, db, native, cwd, cursor):
        updated, part, message = cursor if _valid(cursor) else (0, 0, 0)
        parts = db.execute(PARTS, (native, updated, part, BATCH)).fetchall()
        messages = db.execute(USER_MESSAGES, (native, message, BATCH)).fetchall()
        entries = []
        for _, _, id, ordinal, kind, blob, created in parts:
            items = history.row_items(id, ordinal, kind, blob, cwd, history.stamp(created))
            finished = any(item.type == "tool_result" for item in items)
            entries += [(created, item) for item in items if item.type != "tool_call" or finished]
        for _, id, kind, created, blob in messages:
            entries += [(created, item) for item in history.message_items(db, (id, kind, created, blob), cwd)]
        moved = [parts[-1][1], parts[-1][0]] if parts else [updated, part]
        moved.append(messages[-1][0] if messages else message)
        more = len(parts) == BATCH or len(messages) == BATCH
        return cwd, [item for _, item in sorted(entries, key=lambda e: e[0])], moved, more
