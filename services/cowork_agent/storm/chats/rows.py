"""The conversation's rows (design ch 08 §2, ch 11, ch 11 §16.2): chats,
messages, threads and hops, each written with its event in the caller's
transaction (``Writes``), and read as the routes and the tools show them.

Runs on the store's thread: plain SQL, no awaiting. The events are the
stream's state vocabulary (ch 09 §3):

* ``message`` — a new message, its whole view (the seq is its order);
* ``thread`` — ``{"ts", …}``: the whole view when a thread is created, then
  only the columns that changed;
* ``hop`` — a hop, without its note (the route shows the note), and
  ``{"id", "state"}`` when its state moves;
* ``reaction`` — ``{"message_id", "emoji", "by"}``.

The text an agent or the person writes (a message, a hop's note, a thread's
title and status) is stored redacted (ch 16 §3), so a row and its event say
the same.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable, Mapping, Sequence

from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.chats import thread_status
from services.cowork_agent.storm.redact import redact, redact_data
from services.cowork_agent.storm.store import scrub

ID_HEX = 16
WORKSPACE = "workspace"
PROJECT = "project"
THREAD_STATES = ("working", "waiting", "stalled", "needs_reply", "needs_approval", "done", "failed", "stopped",
                 "resolved", "paused")
HOP_KINDS = ("forward", "relay", "brief", "ask", "status", "answer")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:ID_HEX]}"


# ── chats ────────────────────────────────────────────────────────────────────

CHAT_COLUMNS = "id, kind, project_pid, project_name, created_at, settings, retired_at"
#: A retired chat's key: it gives up its project's key, so a new project of that name gets a chat of its own.
RETIRED_KEY = "retired:{id}"


def chat_view(row: Sequence[Any]) -> dict[str, Any]:
    chat_id, kind, pid, name, created_at, settings, retired_at = row
    return {"id": chat_id, "kind": kind, "project_pid": None if retired_at else pid, "project": name,
            "created_at": created_at, "settings": json.loads(settings), "retired_at": retired_at}


def get_chat(conn, chat_id: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE id = ?", (chat_id,)).fetchone()
    return chat_view(row) if row else None


def workspace_chat(w: Writes) -> dict[str, Any]:
    """The one workspace chat, created the first time it is needed."""
    row = w.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'workspace'").fetchone()
    if row is None:
        w.execute("INSERT INTO chats (id, kind, created_at) VALUES (?, 'workspace', ?)", (new_id("chat"), w.now))
        row = w.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'workspace'").fetchone()
    return chat_view(row)


def project_chat(w: Writes, *, name: str, pid: str | None) -> tuple[dict[str, Any], bool]:
    """A project's chat, created the first time (ch 08 §5: its id is assigned
    once). It is keyed by the project's pid, or by its folder name until the
    pid exists, and then moved onto the pid once. A new one is said on the
    stream (a ``chat`` event with its kind, project and created_at). Returns
    the chat and whether it was just created."""
    key = pid or name
    row = w.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE kind = 'project' AND (project_pid = ? "
                    "OR (project_pid = project_name AND project_name = ?))", (key, name)).fetchone()
    created = row is None
    if created:
        chat_id = new_id("chat")
        w.execute("INSERT INTO chats (id, kind, project_pid, project_name, created_at) VALUES (?, 'project', ?, ?, ?)",
                  (chat_id, key, name, w.now))
        w.append("chat", {"id": chat_id, "kind": "project", "project": name, "created_at": w.now}, chat_id=chat_id)
    elif (row[2], row[3]) != (key, name):           # the pid appeared, or the folder was renamed
        w.execute("UPDATE chats SET project_pid = ?, project_name = ? WHERE id = ?", (key, name, row[0]))
    row = w.execute(f"SELECT {CHAT_COLUMNS} FROM chats WHERE project_pid = ?", (key,)).fetchone()
    return chat_view(row), created


def live_project_chat(conn, *, name: str, pid: str | None) -> str | None:
    """The live chat of the project ``name``, by its folder name or its pid."""
    row = conn.execute("SELECT id FROM chats WHERE kind = 'project' AND retired_at IS NULL AND (project_name = ? "
                       "OR (? IS NOT NULL AND project_pid = ?)) ORDER BY project_name = ? DESC LIMIT 1",
                       (name, pid, pid, name)).fetchone()
    return row[0] if row else None


def retire_project_chat(w: Writes, *, name: str, pid: str | None) -> tuple[str, list[str]] | None:
    """Its project was removed through XO (§0.102): the chat is kept,
    readable by its id, but gives up its project's key, and its live sessions
    are retired with it. Their queued inputs will never run: they are
    dropped, scrubbed of what the person typed (§0.112). Returns the chat's id
    and the sessions retired, or None when the project had no live chat."""
    chat_id = live_project_chat(w.tx.conn, name=name, pid=pid)
    if chat_id is None:
        return None
    w.execute("UPDATE chats SET retired_at = ?, project_pid = ? WHERE id = ?",
              (w.now, RETIRED_KEY.format(id=chat_id), chat_id))
    w.append("chat", {"id": chat_id, "retired_at": w.now, "why": "project_removed"}, chat_id=chat_id)
    sessions = []
    for session_id, status, epoch in w.execute(
            "UPDATE sessions SET retired_at = ?, retired_reason = 'project_removed', updated_at = ? WHERE chat_id = ? "
            "AND retired_at IS NULL RETURNING id, status, epoch", (w.now, w.now, chat_id)).fetchall():
        dropped = [wake_id for (wake_id,) in w.execute(
            "UPDATE wakes SET state = 'dropped', done_at = ? WHERE session_id = ? AND state = 'queued' RETURNING id",
            (w.now, session_id)).fetchall()]
        scrub(w.tx, dropped)
        if status == "queued":      # it waited to run those: nothing runs a retired session, so it is cold
            status = "cold"
            w.execute("UPDATE sessions SET status = ? WHERE id = ?", (status, session_id))
        w.append("session", {"status": status, "reason": "retired", "why": "project_removed",
                             **({"wakes_dropped": dropped} if dropped else {})},
                 session_id=session_id, chat_id=chat_id, epoch=epoch)
        sessions.append(session_id)
    return chat_id, sessions


# ── messages ─────────────────────────────────────────────────────────────────

MESSAGE_COLUMNS = ("id, seq, chat_id, thread_ts, author_kind, author_id, author_session_id, text, reply_to, "
                   "client_id, extra, created_at")


def message_view(row: Sequence[Any]) -> dict[str, Any]:
    (message_id, seq, chat_id, thread_ts, author_kind, author_id, author_session_id, text, reply_to, _client_id,
     extra, created_at) = row
    return {"id": message_id, "seq": seq, "chat_id": chat_id, "thread_ts": thread_ts, "author_kind": author_kind,
            "author_id": author_id, "author_session_id": author_session_id, "text": text, "reply_to": reply_to,
            "extra": json.loads(extra), "created_at": created_at}


def get_message(conn, message_id: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE id = ?", (message_id,)).fetchone()
    return message_view(row) if row else None


def root_of(conn, message: Mapping[str, Any]) -> dict[str, str]:
    """``{chat_id, message_id}`` of the message a forwarded copy was first made from (itself when no copy)."""
    seen: set[str] = set()
    while forwarded := (message["extra"] or {}).get("forwarded_from"):
        if forwarded.get("root"):
            return dict(forwarded["root"])
        earlier = get_message(conn, forwarded["message_id"])
        if earlier is None or earlier["id"] in seen:
            return {"chat_id": forwarded["chat_id"], "message_id": forwarded["message_id"]}
        seen.add(earlier["id"])
        message = earlier
    return {"chat_id": message["chat_id"], "message_id": message["id"]}


def forwarded_copy(w: Writes, message: Mapping[str, Any], *, chat_id: str, via: list[str],
                   attachments: list | None = None) -> dict[str, Any]:
    """A copy of ``message`` in ``chat_id`` keeping its true author and words, with ``forwarded_from`` and its root."""
    return add_message(w, chat_id=chat_id, author_kind=message["author_kind"], author_id=message["author_id"],
                       text=message["text"],
                       extra={"forwarded_from": {"chat_id": message["chat_id"], "message_id": message["id"],
                                                 "via": via, "root": root_of(w, message)},
                              **({"attachments": attachments} if attachments else {})})


def attachment_ids(conn, chat_id: str) -> set[str]:
    """Every attachment id a message of the chat names."""
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT json_extract(j.value, '$.id') FROM messages m, json_each(m.extra, '$.attachments') j "
        "WHERE m.chat_id = ?", (chat_id,)) if row[0]}


def add_message(w: Writes, *, chat_id: str, author_kind: str, text: str, thread_ts: str | None = None,
                author_id: str | None = None, author_session_id: str | None = None, reply_to: str | None = None,
                extra: Mapping[str, Any] | None = None, client_id: str | None = None,
                message_id: str | None = None) -> dict[str, Any]:
    """One message with its ``message`` event. With a ``client_id`` already
    used in this chat, the stored message is returned and nothing is
    written (a retried POST stores one message). ``message_id`` is for a
    thread's root whose id was needed first (its worktree is named by it)."""
    if client_id is not None:
        row = w.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND client_id = ?",
                        (chat_id, client_id)).fetchone()
        if row is not None:
            return message_view(row)
    message_id = message_id or new_id("cmsg")
    text, extra = redact(text), redact_data(dict(extra or {}))
    view = {"id": message_id, "chat_id": chat_id, "thread_ts": thread_ts, "author_kind": author_kind,
            "author_id": author_id, "author_session_id": author_session_id, "text": text, "reply_to": reply_to,
            "extra": dict(extra or {}), "created_at": w.now}
    seq = w.append("message", view, chat_id=chat_id, thread_ts=thread_ts, session_id=author_session_id)
    if author_kind == "owner":
        _tell_running_turn(w, chat_id, thread_ts, message_id)
    if thread_ts is not None:
        touch_thread(w, chat_id, thread_ts)
    w.execute(f"INSERT INTO messages ({MESSAGE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, json(?), ?)",
              (message_id, seq, chat_id, thread_ts, author_kind, author_id, author_session_id, text, reply_to,
               client_id, json.dumps(view["extra"]), w.now))
    return {**view, "seq": seq}


def _tell_running_turn(w: Writes, chat_id: str, thread_ts: str | None, message_id: str) -> None:
    """In the turn's own events, because a session's history has no messages: its next steps go below this one."""
    for turn, session, epoch in w.execute(
            "SELECT t.id, t.session_id, t.epoch FROM sessions s JOIN turns t ON t.session_id = s.id "
            "WHERE s.chat_id = ? AND s.thread_ts IS ? AND t.status = 'running'", (chat_id, thread_ts)).fetchall():
        w.append("step.message", {"message_id": message_id}, chat_id=chat_id, thread_ts=thread_ts,
                 session_id=session, turn_id=turn, epoch=epoch)


def add_reaction(w: Writes, message: Mapping[str, Any], *, emoji: str, by: str) -> None:
    extra = dict(message["extra"])
    extra["reactions"] = [*extra.get("reactions", []), {"emoji": emoji, "by": by, "at": w.now}]
    w.execute("UPDATE messages SET extra = json(?) WHERE id = ?", (json.dumps(extra), message["id"]))
    w.append("reaction", {"message_id": message["id"], "emoji": emoji, "by": by}, chat_id=message["chat_id"],
             thread_ts=message["thread_ts"])


#: SQL, true for a ``messages`` row aliased ``m`` that is shown: neither in a
#: deleted thread nor the timeline message that roots one (each a primary-key
#: lookup).
MESSAGE_SHOWN = ("NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id AND d.ts = m.thread_ts "
                 "AND d.deleted_at IS NOT NULL) AND NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id "
                 "AND d.ts = m.id AND d.deleted_at IS NOT NULL)")


def in_shown_thread(alias: str) -> str:
    """SQL, true for a row aliased ``alias`` (with ``chat_id``, ``thread_ts``) that isn't in a deleted thread."""
    return (f"NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = {alias}.chat_id AND d.ts = {alias}.thread_ts "
            "AND d.deleted_at IS NOT NULL)")


def page_messages(conn, *, chat_id: str, thread_ts: str | None, timeline: bool, after_seq: int = 0,
                  before_seq: int | None = None, limit: int = 30) -> list[dict[str, Any]]:
    """A page of a timeline or one thread by seq, oldest first; a deleted thread's messages and root are hidden."""
    backwards = before_seq is not None and not after_seq
    where = "thread_ts IS NULL" if timeline else "thread_ts = :thread"
    rows = conn.execute(
        f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE chat_id = :chat AND {where} AND seq > :after "
        f"AND (:before IS NULL OR seq < :before) AND {MESSAGE_SHOWN} ORDER BY seq {'DESC' if backwards else 'ASC'} "
        "LIMIT :limit",
        {"chat": chat_id, "thread": thread_ts, "after": after_seq, "before": before_seq, "limit": limit}).fetchall()
    return [message_view(r) for r in (reversed(rows) if backwards else rows)]


def latest_messages(conn, *, chat_id: str, thread_ts: str | None, limit: int) -> list[dict[str, Any]]:
    """The newest ``limit`` messages of a timeline or thread, oldest first; none of a deleted thread."""
    rows = conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE chat_id = ? AND thread_ts IS ? "
                        f"AND {MESSAGE_SHOWN} ORDER BY seq DESC LIMIT ?", (chat_id, thread_ts, limit)).fetchall()
    return [message_view(r) for r in reversed(rows)]


def search_messages(conn, *, chat_id: str, thread_ts: str | None, words: Sequence[str],
                    limit: int) -> list[dict[str, Any]]:
    """The chat's messages holding every one of ``words`` anywhere in their
    text (ASCII letters in any case, as SQLite's LIKE compares), newest
    first: on its timeline and in its threads, or in thread ``thread_ts``
    alone; none of a deleted thread. A plain scan
    with no index to keep: at most about 200 ms over 136k messages, 100 times
    the 12-07..12-21 store."""
    def like(word: str) -> str:
        return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    matches = " AND ".join(["m.text LIKE ? ESCAPE '\\'"] * len(words))
    scope = "AND m.thread_ts = ?" if thread_ts else ""
    rows = conn.execute(f"SELECT {MESSAGE_COLUMNS} FROM messages m WHERE m.chat_id = ? {scope} AND {matches} "
                        f"AND {MESSAGE_SHOWN} ORDER BY seq DESC LIMIT ?",
                        (chat_id, *([thread_ts] if thread_ts else []), *map(like, words), limit)).fetchall()
    return [message_view(r) for r in rows]


# ── threads ──────────────────────────────────────────────────────────────────

THREAD_COLUMNS = ("chat_id, ts, title, label, resolved_at, session_id, cwd, branch, worktree_path, "
                  "base_commit, status_md, outputs, created_at, updated_at, summary, summary_at")


def thread_view(conn, row: Sequence[Any]) -> dict[str, Any]:
    (chat_id, ts, title, label, resolved_at, session_id, cwd, branch, worktree_path, base_commit, status_md,
     outputs, created_at, updated_at, summary, summary_at) = row
    view = {"chat_id": chat_id, "ts": ts, "title": title, "label": label, "resolved_at": resolved_at,
            "session_id": session_id, "cwd": cwd, "branch": branch, "worktree_path": worktree_path,
            "base_commit": base_commit, "status_md": status_md, "outputs": json.loads(outputs),
            "created_at": created_at, "updated_at": updated_at, "summary": summary, "summary_at": summary_at}
    run = run_of(conn, ts)
    return {**view, **thread_status.read(conn, view), **run,
            "result": latest_result(conn, chat_id, ts, with_found=run["job"] is not None)}


def run_of(conn, ts: str) -> dict[str, Any]:
    """What started the thread, from its root message's ``extra``: the
    ``job`` whose run it is, whether it is a ``try``, the ``persona`` it runs
    as, and the workspace chat it was ``started_by`` (each None when not).
    A thread from before ``started_by`` was kept has it from the owner's
    request its brief opened."""
    row = conn.execute("SELECT extra, (SELECT r.workspace_chat FROM hops h JOIN workspace_requests r ON r.id = h.id "
                       "WHERE h.chat_id = m.chat_id AND h.thread_ts = m.id AND h.kind = 'brief') "
                       "FROM messages m WHERE id = ?", (ts,)).fetchone()
    extra, asked_in = (json.loads(row[0]), row[1]) if row else ({}, None)
    return {"job": extra.get("job"), "try": bool(extra.get("try")), "persona": extra.get("persona"),
            "started_by": extra.get("started_by") or ({"chat_id": asked_in} if asked_in else None)}


def latest_result(conn, chat_id: str, ts: str, *, with_found: bool = True) -> dict[str, Any] | None:
    """The thread's latest result: its summary, and the ``found`` its
    ``submit_result`` call said (None when it said nothing, or when not
    ``with_found``: only a scheduled run's ``found`` means something, and
    finding it walks the session's events)."""
    row = conn.execute("SELECT r.id, r.summary, r.submitted_by FROM results r JOIN tasks t ON t.id = r.task_id "
                       "WHERE t.chat_id = ? AND t.thread_ts = ? ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
                       (chat_id, ts)).fetchone()
    if row is None:
        return None
    if not with_found:
        return {"found": None, "summary": row[1]}
    found = conn.execute("SELECT json_extract(data, '$.found') FROM events WHERE session_id = ? AND type = 'comms.call' "
                         "AND json_extract(data, '$.result_id') = ? ORDER BY seq DESC LIMIT 1",
                         (row[2], row[0])).fetchone()
    return {"found": None if found is None or found[0] is None else bool(found[0]), "summary": row[1]}


def get_thread(conn, chat_id: str, ts: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads WHERE chat_id = ? AND ts = ?", (chat_id, ts)).fetchone()
    return thread_view(conn, row) if row else None


def list_threads(conn, chat_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
    """A chat's threads, the most recently active first; a deleted one is never listed."""
    rows = conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads WHERE chat_id = ? AND deleted_at IS NULL "
                        "ORDER BY updated_at DESC, ts DESC LIMIT ?",
                        (chat_id, -1 if limit is None else limit)).fetchall()
    return [thread_view(conn, r) for r in rows]


def deletable(conn, chat_id: str, ts: str) -> bool:
    """Whether the person can delete this thread: a current chat's, not deleted, a thread session's (``can_delete``)."""
    row = conn.execute("SELECT c.retired_at, t.deleted_at, s.role FROM threads t JOIN chats c ON c.id = t.chat_id "
                       "LEFT JOIN sessions s ON s.id = t.session_id WHERE t.chat_id = ? AND t.ts = ?",
                       (chat_id, ts)).fetchone()
    return row is not None and row[0] is None and row[1] is None and row[2] == "thread"


def deleted(conn, chat_id: str, ts: str) -> tuple[str, str | None] | None:
    """``(deleted_at, purged_at)`` of a deleted thread; None for a live or missing one."""
    row = conn.execute("SELECT deleted_at, purged_at FROM threads WHERE chat_id = ? AND ts = ? AND deleted_at IS NOT "
                       "NULL", (chat_id, ts)).fetchone()
    return (row[0], row[1]) if row else None


def add_thread(w: Writes, *, chat_id: str, ts: str, title: str, session_id: str, cwd: str) -> dict[str, Any]:
    title = redact(title)
    w.execute("INSERT INTO threads (chat_id, ts, title, session_id, cwd, created_at, updated_at) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)", (chat_id, ts, title, session_id, cwd, w.now, w.now))
    view = get_thread(w, chat_id, ts)
    w.append("thread", {**view, "can_delete": deletable(w, chat_id, ts)}, chat_id=chat_id, thread_ts=ts,
             session_id=session_id)
    return view


#: The thread's columns that hold words an agent wrote.
REDACTED_THREAD_COLUMNS = ("title", "status_md", "summary")


def update_thread(w: Writes, chat_id: str, ts: str, **changes: Any) -> dict[str, Any]:
    """Set the changed columns and append ``thread {ts, …changes}``; a no-op
    change writes nothing. Returns the thread as it now is."""
    before = get_thread(w, chat_id, ts)
    changes.update({k: redact(changes[k]) for k in REDACTED_THREAD_COLUMNS if changes.get(k)})
    changed = {k: v for k, v in changes.items() if before[k] != v}
    if changed:
        sets = ", ".join(f"{k} = json(?)" if k == "outputs" else f"{k} = ?" for k in changed)
        w.execute(f"UPDATE threads SET {sets}, updated_at = ? WHERE chat_id = ? AND ts = ?",
                  (*(json.dumps(v) if k == "outputs" else v for k, v in changed.items()), w.now, chat_id, ts))
        current = get_thread(w, chat_id, ts)
        w.append("thread", {"ts": ts, **changed, **{key: current[key] for key in thread_status.KEYS}},
                 chat_id=chat_id, thread_ts=ts, session_id=before["session_id"])
    return get_thread(w, chat_id, ts)


def touch_thread(w: Writes, chat_id: str, ts: str) -> None:
    """Something happened in the thread (a message, a card): its last
    activity moves, which the threads list sorts by and handoffs show."""
    w.execute("UPDATE threads SET updated_at = ? WHERE chat_id = ? AND ts = ?", (w.now, chat_id, ts))


def latest_card(conn, chat_id: str, ts: str, *, include_seq: bool = False) -> dict[str, Any] | None:
    columns = "card, seq" if include_seq else "card"
    row = conn.execute(f"SELECT {columns} FROM cards WHERE chat_id = ? AND thread_ts = ? ORDER BY seq DESC LIMIT 1",
                       (chat_id, ts)).fetchone()
    if row is None:
        return None
    card = json.loads(row[0])
    if include_seq:
        card["seq"] = row[1]
    return card


# ── hops ─────────────────────────────────────────────────────────────────────

HOP_COLUMNS = ("id, seq, chat_id, thread_ts, kind, from_role, from_session, to_role, to_session, via, cause, message_ids, "
               "note, wake_id, state, created_at, delivered_at, answered_at")


def hop_view(row: Sequence[Any]) -> dict[str, Any]:
    (hop_id, seq, chat_id, thread_ts, kind, from_role, from_session, to_role, to_session, via, cause, message_ids, note,
     wake_id, state, created_at, delivered_at, answered_at) = row
    return {"id": hop_id, "seq": seq, "chat_id": chat_id, "thread_ts": thread_ts, "kind": kind, "from_role": from_role,
            "from_session": from_session, "to_role": to_role, "to_session": to_session, "via": json.loads(via),
            "cause": cause, "message_ids": json.loads(message_ids), "note": note, "wake_id": wake_id, "state": state,
            "created_at": created_at, "delivered_at": delivered_at, "answered_at": answered_at}


#: How far down the line each role sits: hops go down to work, up to report.
LEVEL = {"workspace-coordinator": 0, "project-coordinator": 1, "thread": 2}


def add_hop(w: Writes, *, chat_id: str, thread_ts: str | None, kind: str, from_role: str, from_session: str | None,
            to_role: str, to_session: str | None, via: Iterable[str] = (), cause: str | None = None,
            message_ids: Iterable[str] = (), note: str | None = None, wake_id: str | None = None,
            hop_id: str | None = None) -> dict[str, Any]:
    """One hop (ch 11 §16.2), ``sent``, with its ``hop`` event; sent up the
    line, it answers the delivered hops that came down it from its receiver.
    Pass ``hop_id`` when the wake's id is made from it."""
    hop_id = hop_id or new_id("hop")
    note = redact(note) if note else note
    view = {"id": hop_id, "chat_id": chat_id, "thread_ts": thread_ts, "kind": kind, "from_role": from_role,
            "from_session": from_session, "to_role": to_role, "to_session": to_session, "via": list(via),
            "cause": cause, "message_ids": list(message_ids), "note": note, "wake_id": wake_id, "state": "sent",
            "created_at": w.now, "delivered_at": None, "answered_at": None}
    seq = w.append("hop", {k: v for k, v in view.items() if k != "note"}, chat_id=chat_id, thread_ts=thread_ts,
                   session_id=from_session)
    w.execute(f"INSERT INTO hops ({HOP_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, json(?), ?, json(?), ?, ?, ?, ?, "
              "NULL, NULL)", (hop_id, seq, chat_id, thread_ts, kind, from_role, from_session, to_role, to_session,
                              json.dumps(view["via"]), cause, json.dumps(view["message_ids"]), note, wake_id, "sent",
                              w.now))
    if from_session and to_session and LEVEL.get(from_role, -1) > LEVEL.get(to_role, LEVEL["thread"] + 1):
        # A hop back up the line answers what came down it and was taken
        # (ch 11 §16.2): a thread's ask or failed status answers its brief
        # and the coordinator's follow-ups to it. Questions sent up (an ask
        # to the coordinator or the workspace) are answered by the call that
        # answers them.
        answer_taken(w, sender=to_session, receiver=from_session)
    return {**view, "seq": seq}


def answer_taken(w: Writes, *, sender: str, receiver: str) -> None:
    """The hops ``sender`` sent down to ``receiver`` that it took are
    answered: ``receiver`` reported back up the line (a hop, a reply, a
    report or a result)."""
    for (earlier,) in w.execute("SELECT id FROM hops WHERE from_session = ? AND to_session = ? "
                                "AND state = 'delivered'", (sender, receiver)).fetchall():
        set_hop_state(w, earlier, "answered")


def set_hop_state(w: Writes, hop_id: str, state: str) -> bool:
    """Move a hop on (``sent`` → ``delivered`` → ``answered``, never back)."""
    column = {"delivered": "delivered_at", "answered": "answered_at"}[state]
    allowed = ("sent",) if state == "delivered" else ("sent", "delivered")
    row = w.execute(f"UPDATE hops SET state = ?, {column} = ? WHERE id = ? AND state IN ({', '.join('?' * len(allowed))}) "
                    "RETURNING chat_id, thread_ts", (state, w.now, hop_id, *allowed)).fetchone()
    if row is None:
        return False
    w.append("hop", {"id": hop_id, "state": state}, chat_id=row[0], thread_ts=row[1])
    return True
