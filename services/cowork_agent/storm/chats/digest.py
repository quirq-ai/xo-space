"""What a project coordinator no longer hears through wakes, read at the
top of its next real turn (w5-w7-design W5, "Wakes that go away").

A thread's question, result, failure and going quiet wake its coordinator,
each with its own wake; its reports, its other inputs and the items it
opens for the owner don't. ``SinceLastTurn`` is the engine's ``TurnNote``
that gives the coordinator the rest at its next turn, whatever starts it: a
``<since-last-turn>`` block, built from the store, of what happened in its
chat's threads since the chat's coordinator last took a turn (any of its
incarnations, so a successor hears what its predecessor never did): each
task's new latest report, each item a thread opened that is still open,
the owner's own words in a thread, and each runtime its project allows that
``create_task`` now offers or no longer does. Nothing new gives no block. The
bound is to the second, so something at its very edge may be told twice,
never missed; ``read_state`` has the whole picture.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from services.cowork_agent.storm import runtime_policy
from services.cowork_agent.storm.chats import router as chat_router
from services.cowork_agent.storm.chats.envelope import escape_attr, escape_text
from services.cowork_agent.storm.engine.ports import iso
from services.cowork_agent.storm.notices import RUNTIMES_CHANGED, runtime_line

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.adapters.contract import SessionSpec
    from services.cowork_agent.storm.engine import Engine
    from services.cowork_agent.storm.engine.session import Meta

#: The roles told: a project coordinator is the one whose threads report to it.
TOLD_ROLES = ("project-coordinator", "workspace-coordinator")
#: How many lines a block holds, the latest kept; the rest are counted.
LISTED = 30
INTRO = ("What happened in this project since your last turn, from XO's records. Results, failures and quiet "
         "threads wake you on their own; none of this did. read_state has the whole picture.")
#: The workspace coordinator's: only the work its forwards of the owner's requests started.
WORKSPACE_INTRO = ("What the work on the owner's requests you forwarded did since your last turn, from XO's records. "
                   "Results, failures and quiet threads wake you on their own; none of this did. read_state lists "
                   "your requests.")
OWNER_IN_THREAD = ("The owner's messages in a thread are their own instructions for that thread: never contradict "
                   "them.")


class SinceLastTurn:
    """``ports.TurnNote``: what a coordinator's threads did since its chat's
    coordinator last took a turn. The bound is read from the store, so
    nothing is kept between turns."""

    async def note(self, engine: Engine, meta: Meta, spec: SessionSpec | None, since: str) -> str | None:
        if meta.role not in TOLD_ROLES or not meta.chat_id:
            return None
        lines = await engine.store.read(lambda conn: _lines(conn, meta.chat_id, meta.role, since))
        if not lines:
            return None
        kept = lines[-LISTED:]
        earlier = [f"{len(lines) - len(kept)} earlier, in read_state."] if len(lines) > len(kept) else []
        owner = [OWNER_IN_THREAD] if any(kind == "owner" for _at, kind, _text in kept) else []
        intro = WORKSPACE_INTRO if meta.role == "workspace-coordinator" else INTRO
        body = "\n".join(escape_text(line) for line in
                         (intro, *earlier, *(f"- {text}" for _at, _kind, text in kept), *owner))
        return (f'<since-last-turn current-time="{escape_attr(iso(engine.clock.time()))}">\n{body}\n'
                "</since-last-turn>")

    def delivered(self, meta: Meta) -> None:
        """Nothing to move: the next bound is the turn this input starts."""


def _lines(conn: sqlite3.Connection, chat_id: str, role: str, since: str) -> list[tuple[str, str, str]]:
    """``(at, kind, line)`` for each thing since the chat's last coordinator
    turn (``since``, the session's own bound, when there is none), oldest
    first."""
    last = conn.execute("SELECT max(t.started_at) FROM turns t JOIN sessions s ON s.id = t.session_id "
                        "WHERE s.chat_id = ? AND s.role = ?", (chat_id, role)).fetchone()[0]
    bound = last or since
    if role == "workspace-coordinator":
        return _workspace_lines(conn, chat_id, bound)
    found: list[tuple[str, str, str]] = []
    # Every report since then, not only each task's newest: a thread may report several times between turns.
    for ts, title, report, at in conn.execute(
            "SELECT t.thread_ts, th.title, r.text, r.at FROM task_reports r JOIN tasks t ON t.id = r.task_id "
            "JOIN threads th ON th.chat_id = t.chat_id AND th.ts = t.thread_ts WHERE t.chat_id = ? AND r.at >= ? "
            "ORDER BY r.seq", (chat_id, bound)):
        found.append((at, "report", f"Thread {_named(title, ts)} reported at {at}: {report}"))
    for item, ts, title, kind, blocking, asked, at in conn.execute(
            "SELECT r.id, r.thread_ts, th.title, r.kind, r.blocking, r.title, r.created_at FROM review_items r "
            "JOIN threads th ON th.chat_id = r.chat_id AND th.ts = r.thread_ts WHERE r.chat_id = ? "
            "AND r.state = 'open' AND r.origin IN ('cli', 'agent') AND r.created_at >= ?", (chat_id, bound)):
        how = f"{kind}, blocking" if blocking else kind
        found.append((at, "item", f"Thread {_named(title, ts)} asked the owner ({how}): {asked}. Review item {item}: "
                                  "add context with annotate_review or tell the owner here; never decide it."))
    for ts, title, text, at in conn.execute(
            "SELECT m.thread_ts, th.title, m.text, m.created_at FROM messages m JOIN threads th "
            "ON th.chat_id = m.chat_id AND th.ts = m.thread_ts WHERE m.chat_id = ? AND m.author_kind = 'owner' "
            "AND m.created_at >= ?", (chat_id, bound)):
        found.append((at, "owner", f"The owner wrote in thread {_named(title, ts)} at {at}: {text}"))
    policy = None
    for at, data in conn.execute("SELECT ts, data FROM events WHERE type = ? AND ts >= ? ORDER BY seq",
                                 (RUNTIMES_CHANGED, bound)):
        change = json.loads(data)
        if policy is None:
            policy = runtime_policy.effective(chat_router.read_setting(conn, runtime_policy.SPACE_KEY, {}),
                                              chat_router.read_setting(conn, runtime_policy.project_key(chat_id), {}))
        if policy.permits(change["runtime"]) and (line := runtime_line(change["runtime"], change["before"],
                                                                       change["after"], at)):
            found.append((at, "runtime", line))
    return sorted(found, key=lambda entry: entry[0])


def _workspace_lines(conn: sqlite3.Connection, chat_id: str, bound: str) -> list[tuple[str, str, str]]:
    """The reports of the threads that serve the workspace's requests still
    open, each named with its project and request. Outcomes wake it; the
    owner's words in a project and runtime changes are the project's."""
    found: list[tuple[str, str, str]] = []
    for request, project, ts, title, report, at in conn.execute(
            "SELECT q.id, coalesce(c.project_name, c.project_pid, q.project_chat), t.thread_ts, th.title, r.text, "
            "r.at FROM workspace_requests q JOIN workspace_request_threads l ON l.request_id = q.id "
            "JOIN chats c ON c.id = l.chat_id JOIN tasks t ON t.chat_id = l.chat_id AND t.thread_ts = l.thread_ts "
            "JOIN task_reports r ON r.task_id = t.id JOIN threads th ON th.chat_id = t.chat_id AND th.ts = t.thread_ts "
            "WHERE q.workspace_chat = ? AND q.state IN ('open', 'stopped') AND r.at >= ? ORDER BY r.seq",
            (chat_id, bound)):
        found.append((at, "report", f"Project “{project}”, thread {_named(title, ts)} (request {request}) reported "
                                    f"at {at}: {report}"))
    return found


def _named(title: Any, ts: str) -> str:
    return f"“{title or ts}” ({ts})"
