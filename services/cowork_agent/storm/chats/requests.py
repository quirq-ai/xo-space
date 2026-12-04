"""The owner's workspace requests: what they asked the workspace
coordinator that it handed to a project, and what became of it.

A request is opened by ``forward_to_project`` when the call copies one of
the owner's own messages of the workspace chat into a project (never with
``ask_id``: a relay between projects is the asking project's business,
not the owner's request here). Its id is the forward hop's.

It is linked to the threads that serve it by what the project's
coordinator did, not by what it cited: a ``create_task`` anchored on the
copy links at once, and any brief or relay to a thread written in the input
that took the forward links when that input ends (``lifecycle``). Its
threads' outcomes (a result, a failure, going quiet, a stop, a deletion), a
direct answer by the project's coordinator, or that coordinator failing on
it, move it and tell the workspace coordinator: a ``status`` hop from XO
(``from_session`` NULL, so ``rows.answer_taken`` never runs: hop states stay
exactly as they were) and a ``later``, background wake, idempotent by id.
The project's coordinator is still woken as before; this is in addition.

Once a request leaves ``open`` its threads' later rounds are the project's
own: a follow-up from the workspace is a new forward, so a new request.
Rows are conversation plumbing like hops, so they have an event each and
no ledger entry.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Mapping

from services.cowork_agent.storm.chats import envelope, rows
from services.cowork_agent.storm.engine import Wake
from services.cowork_agent.storm.redact import redact

if TYPE_CHECKING:
    import sqlite3

    from services.cowork_agent.storm.engine import Writes

STATES = ("open", "answered", "done", "stopped", "failed", "cancelled")
#: The states a request's threads can still move it out of (a stop is undone by a follow-up).
LIVE = ("open", "stopped")
#: How much of the owner's words a request keeps, for read_state, the digest and the handoff.
EXCERPT = 160
#: How long a request that left ``open`` stays listed by ``read_state``.
LISTED_DAYS = 7
COLUMNS = ("id", "workspace_chat", "project_chat", "message_id", "excerpt", "state", "outcome", "created_at",
           "updated_at")
_SELECT = f"SELECT {', '.join(COLUMNS)} FROM workspace_requests"
#: What a wake to the workspace coordinator says about each outcome.
WHAT = {
    "done": "handed back a result",
    "answered": "answered it directly",
    "failed": "failed",
    "idle": "went quiet with its task open",
    "stopped": "was stopped by the project's coordinator",
    "resumed": "was resumed by the project's coordinator",
    "cancelled": "was deleted by the owner",
}
TELL = ("This is about a request the owner made in your chat. Check it (fetch_thread, read_state) and tell the "
        "owner the outcome in a few lines, naming the evidence; if it is incomplete or wrong, forward a follow-up "
        "to the project citing the owner's message. If the owner was already told here, end with "
        "no_reply_needed.")


def view(row: Iterable[Any]) -> dict[str, Any]:
    return dict(zip(COLUMNS, row))


def get(conn: sqlite3.Connection | Writes, request_id: str) -> dict[str, Any] | None:
    row = conn.execute(f"{_SELECT} WHERE id = ?", (request_id,)).fetchone()
    return view(row) if row else None


def owners_message(conn: sqlite3.Connection | Writes, message: Mapping[str, Any],
                   workspace_chat: str) -> bool:
    """Whether ``message`` (an original a forward copies) is the owner's own,
    on the workspace chat's timeline or in it: what makes a forward a request."""
    return message["chat_id"] == workspace_chat and message["author_kind"] == "owner"


def open_request(w: Writes, *, hop_id: str, workspace_chat: str, project_chat: str,
                 message: Mapping[str, Any]) -> dict[str, Any]:
    """The request a forward of the owner's ``message`` opens (one per forward hop)."""
    excerpt = redact(" ".join(message["text"].split()))[:EXCERPT]
    w.execute(f"INSERT INTO workspace_requests ({', '.join(COLUMNS)}) VALUES (?, ?, ?, ?, ?, 'open', NULL, ?, ?) "
              "ON CONFLICT (id) DO NOTHING",
              (hop_id, workspace_chat, project_chat, message["id"], excerpt, w.now, w.now))
    w.append("request", {"id": hop_id, "action": "open", "state": "open", "project_chat": project_chat,
                         "message_id": message["id"]}, chat_id=workspace_chat)
    return get(w, hop_id)


def link(w: Writes, request_id: str, chat_id: str, thread_ts: str) -> bool:
    """Link a thread to a request; whether it is new."""
    made = w.execute("INSERT INTO workspace_request_threads (request_id, chat_id, thread_ts) VALUES (?, ?, ?) "
                     "ON CONFLICT DO NOTHING", (request_id, chat_id, thread_ts)).rowcount == 1
    if made:
        request = get(w, request_id)
        w.append("request", {"id": request_id, "action": "link", "chat_id": chat_id, "thread_ts": thread_ts},
                 chat_id=request["workspace_chat"] if request else chat_id)
    return made


def copy_links(w: Writes, chat_id: str, old_ts: str, new_ts: str) -> None:
    """A continuation serves what its predecessor served."""
    for request in of_thread(w, chat_id, old_ts, states=STATES):
        link(w, request["id"], chat_id, new_ts)


def of_thread(conn: sqlite3.Connection | Writes, chat_id: str, thread_ts: str, *,
              states: Iterable[str] = LIVE) -> list[dict[str, Any]]:
    """The requests in ``states`` a thread serves, oldest first."""
    wanted = tuple(states)
    marks = ", ".join("?" * len(wanted))
    return [view(r) for r in conn.execute(
        f"{_SELECT} r WHERE state IN ({marks}) AND EXISTS (SELECT 1 FROM workspace_request_threads l WHERE "
        "l.request_id = r.id AND l.chat_id = ? AND l.thread_ts = ?) ORDER BY created_at, id",
        (*wanted, chat_id, thread_ts))]


def for_call(conn: sqlite3.Connection | Writes, session_id: str, message_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The live requests a coordinator's ``create_task`` or ``message_thread``
    serves: one whose copies it cites, or whose forward the turn it is
    running took."""
    ids = list(dict.fromkeys(message_ids))
    cited = (f"OR EXISTS (SELECT 1 FROM hops h, json_each(h.message_ids) j WHERE h.id = r.id AND j.value IN "
             f"({', '.join('?' * len(ids))}))") if ids else ""
    return [view(row) for row in conn.execute(
        f"{_SELECT} r WHERE state IN ('open', 'stopped') AND (EXISTS (SELECT 1 FROM wakes k JOIN turns u ON "
        "u.id = k.turn_id WHERE k.id = 'deleg:' || r.id AND u.session_id = ? AND u.status = 'running') "
        f"{cited}) ORDER BY created_at, id", (session_id, *ids))]


def taken(conn: sqlite3.Connection | Writes, hop_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The open requests among the forward hops an input took."""
    ids = list(hop_ids)
    if not ids:
        return []
    return [view(row) for row in conn.execute(
        f"{_SELECT} WHERE state = 'open' AND id IN ({', '.join('?' * len(ids))}) ORDER BY created_at, id", ids)]


def threads(conn: sqlite3.Connection | Writes, request_id: str) -> list[tuple[str, str]]:
    return [(c, t) for c, t in conn.execute("SELECT chat_id, thread_ts FROM workspace_request_threads WHERE "
                                            "request_id = ? ORDER BY rowid", (request_id,))]


def serves(conn: sqlite3.Connection | Writes, workspace_chat: str, chat_id: str, thread_ts: str) -> bool:
    """Whether a thread serves any request, open or not, of this workspace chat."""
    return conn.execute("SELECT 1 FROM workspace_request_threads l JOIN workspace_requests r ON r.id = l.request_id "
                        "WHERE r.workspace_chat = ? AND l.chat_id = ? AND l.thread_ts = ? LIMIT 1",
                        (workspace_chat, chat_id, thread_ts)).fetchone() is not None


def of_workspace(conn: sqlite3.Connection | Writes, workspace_chat: str, *, since: str,
                 limit: int) -> list[dict[str, Any]]:
    """The requests ``read_state`` lists: the live ones first, then those that
    changed since ``since``, the latest changed first."""
    return [view(r) for r in conn.execute(
        f"{_SELECT} WHERE workspace_chat = ? AND (state IN ('open', 'stopped') OR updated_at >= ?) "
        "ORDER BY state NOT IN ('open', 'stopped'), updated_at DESC, id LIMIT ?", (workspace_chat, since, limit))]


def move(w: Writes, request: Mapping[str, Any], *, state: str, outcome: str | None) -> dict[str, Any]:
    w.execute("UPDATE workspace_requests SET state = ?, outcome = coalesce(?, outcome), updated_at = ? WHERE id = ?",
              (state, redact(outcome) if outcome else None, w.now, request["id"]))
    w.append("request", {"id": request["id"], "action": "move", "state": state}, chat_id=request["workspace_chat"])
    return get(w, request["id"])


def tell_workspace(w: Writes, request: Mapping[str, Any], *, what: str, cause: str, note: str,
                   thread: Mapping[str, Any] | None = None, state: str | None = None) -> bool:
    """Move ``request`` (to ``state``, when given) and tell the workspace
    coordinator ``what`` happened, once per ``(request, what, cause)``.
    Whether a wake went in: with no live workspace coordinator, or one the
    founder stopped, only the hop and the request's row are written, and the
    next turn reads them in ``read_state`` and its digest. Never raises on a
    refused wake: a thread's own call must not fail because of it."""
    wake_id = f"wsreq:{request['id']}:{what}:{cause}"
    if w.execute("SELECT 1 FROM hops WHERE wake_id = ?", (wake_id,)).fetchone() is not None:
        return False                    # told already (a retried call, a redone input)
    short = " ".join(note.split())
    request = move(w, request, state=state or request["state"], outcome=f"{WHAT.get(what, what)}: {short}"[:2000])
    from services.cowork_agent.storm.chats import live_coordinator   # the package imports this module's users

    coordinator = live_coordinator(w, request["workspace_chat"])
    hop = rows.add_hop(w, chat_id=request["workspace_chat"], thread_ts=None, kind="status", from_role="xo",
                       from_session=None, to_role="workspace-coordinator", to_session=coordinator,
                       via=["project", "xo"], cause=request["id"], message_ids=[request["message_id"]],
                       note=note, wake_id=wake_id)
    if coordinator is None:
        return False
    chat = w.execute("SELECT project_name, project_pid FROM chats WHERE id = ?",
                     (request["project_chat"],)).fetchone()
    project = (chat[0] or chat[1]) if chat else request["project_chat"]
    where = f" in thread “{thread['title']}” ({thread['ts']})" if thread else ""
    said = (f"Your request {request['id']} to project “{project}” (the owner asked: “{request['excerpt']}”, "
            f"message {request['message_id']}): the work{where} {WHAT.get(what, what)}. Request state: "
            f"{request['state']}. {TELL}")
    refused, w.refused = w.refused, None
    try:
        woke = w.wake(coordinator, Wake(id=wake_id, priority="later", reason="request-status", background=True,
                                        text=envelope.relay(sender_role="xo", sender_session=None, note=note,
                                                            reason="request-status", now=w.now, hop=hop["id"],
                                                            system_note=said)))
    finally:
        w.refused = refused
    return woke


def for_thread(w: Writes, *, chat_id: str, thread: Mapping[str, Any], what: str, cause: str, note: str,
               state: str | None = None, states: Iterable[str] = LIVE) -> int:
    """``tell_workspace`` for each request in ``states`` the thread serves; how many."""
    told = 0
    for request in of_thread(w, chat_id, thread["ts"], states=states):
        tell_workspace(w, request, what=what, cause=cause, note=note, thread=thread, state=state)
        told += 1
    return told
