"""What the ``/api/chat/chats*`` routes show and change (design ch 17 §2.2;
ch 10 §3.3; ch 11 §3.1, §7.4, §8, §16.2). The handlers stay thin; this is
where a chat's settings, a thread's view and the person's changes are made.

* A chat shows its router override and its pin ``{agent, model, effort}``
  for its coordinator. A new pin is checked against the runtime's catalog;
  a model or effort reaches a live coordinator from its next turn, and
  another agent recycles the coordinator at its next boundary.
* A thread shows its state, card, worktree, measured agent time and live
  runs. The person resolves and reopens it (idempotent, never starting or
  stopping a turn), resumes it, renames and labels it, and pins its model
  and effort; its agent is fixed once it starts (``agent_locked``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Mapping

from services.cowork_agent.storm.chats import Chats, ChatRefused, check_pin, memory, projects, router, rows
from services.cowork_agent.storm.chats import catchup, chat_permissions, deletion, live_coordinator, thread_scope
from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.presets.common import DEFAULT_SETTING, SETTING_TO_MODE
from services.cowork_agent.storm.runs.operations import KINDS, counts as run_counts
from services.errors import ServiceError

log = logging.getLogger(__name__)

PERSON = "person"
#: The runs a thread's count is of: a command it started, or a run the CLI hides, is no sub-agent.
SUBAGENTS = tuple(k for k in KINDS if k not in ("background_command", "monitor", "internal"))
UNSET = object()
#: The permission modes as the person sees them.
PERMISSION_LABELS = {"auto": "Auto", "skip": "Dangerously Skip"}
PIN_KEYS = ("agent", "model", "effort")


def _pin(conn, scope: str, scope_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT agent, model, effort, permissions, set_by, set_at FROM intelligence "
                       "WHERE scope = ? AND scope_id = ?", (scope, scope_id)).fetchone()
    return dict(zip(("agent", "model", "effort", "permissions", "set_by", "set_at"), row)) if row else {}


def _shown_pin(pin: Mapping[str, Any]) -> dict[str, Any]:
    """A thread's pin as its view shows it: a row that holds only the
    thread's permission mode pins nothing."""
    if pin.get("permissions") and not any(pin.get(k) for k in PIN_KEYS):
        return {}
    return {k: v for k, v in pin.items() if k in PIN_KEYS}


def _set_pin(w: Writes, scope: str, scope_id: str, **fields: Any) -> None:
    """Upsert the conversation's ``intelligence`` row with ``fields``; the
    person set it."""
    w.execute("INSERT INTO intelligence (scope, scope_id, set_by, set_at) VALUES (?, ?, ?, ?) "
              "ON CONFLICT (scope, scope_id) DO UPDATE SET set_by = excluded.set_by, set_at = excluded.set_at",
              (scope, scope_id, PERSON, w.now))
    for column, value in fields.items():
        w.execute(f"UPDATE intelligence SET {column} = ? WHERE scope = ? AND scope_id = ?",
                  (json.dumps(value) if column == "routing" and value is not None else value, scope, scope_id))


# ── chats ────────────────────────────────────────────────────────────────────

def _chat(conn, chat: Mapping[str, Any]) -> dict[str, Any]:
    pin = _pin(conn, "chat", chat["id"])
    return {**chat, "routing": router.chat_override(conn, chat["id"]),
            "pin": {k: pin.get(k) for k in PIN_KEYS}, "seen": catchup.seen(conn, chat["id"]),
            "permission_mode": pin.get("permissions") or DEFAULT_SETTING}


async def list_chats(chats: Chats) -> list[dict[str, Any]]:
    project_chats = await projects.sync(chats)
    workspace = await chats.workspace()
    return await chats.engine.store.read(lambda conn: [_chat(conn, c) for c in (workspace, *project_chats)])


async def get_chat(chats: Chats, chat_id: str) -> dict[str, Any]:
    chat = await chats.chat(chat_id)
    return await chats.engine.store.read(lambda conn: _chat(conn, chat))


async def update_chat(chats: Chats, chat_id: str, *, routing: Any = UNSET, agent: Any = UNSET, model: Any = UNSET,
                      effort: Any = UNSET, permission_mode: Any = UNSET) -> dict[str, Any]:
    chat = await chats.chat(chat_id)
    chats.writable(chat)
    engine = chats.engine
    pin = await engine.store.read(lambda conn: _pin(conn, "chat", chat_id))
    wanted = {k: v for k, v in (("agent", agent), ("model", model), ("effort", effort)) if v is not UNSET}
    stored, reset = wanted, None
    if wanted:
        target = wanted.get("agent", pin.get("agent"))
        _agent, runtime = await chats.runtime_for(target, "run this chat's coordinator")
        stored = await check_pin(runtime, pin, wanted, engine.catalogs)
        reset = stored.pop("effort_reset", None)

    def save(w: Writes) -> None:
        if routing is not UNSET:
            if routing is not None:
                router.check(w, routing["mode"], routing.get("decision_model"))
            _set_pin(w, "chat", chat_id, routing=routing)
        if stored:
            _set_pin(w, "chat", chat_id, **stored)
        if permission_mode is not UNSET:
            _set_pin(w, "chat", chat_id, permissions=permission_mode)
        if reset is not None:
            rows.add_message(w, chat_id=chat_id, author_kind="system", author_id="xo", text=reset["why"])
        w.append("chat", {"id": chat_id, **({"routing": routing} if routing is not UNSET else {}), **stored,
                          **({"permission_mode": permission_mode or DEFAULT_SETTING}
                             if permission_mode is not UNSET else {})},
                 chat_id=chat_id)
    if permission_mode is UNSET:
        await engine.write(save)
    else:
        async with chats.permissions_lock(chat_id):
            was = await engine.store.read(lambda conn: chat_permissions(conn, chat_id)) or DEFAULT_SETTING
            await engine.write(save)
            await _apply_permissions(chats, chat, None, was=was)
    if wanted:
        applied = await _apply_pin(chats, chat, wanted)     # as asked: the engine applies the catalog's meaning too
        if reset is not None:
            reset["applied"] = applied is not False         # the pin holds it; a live coordinator may refuse it
    view = await get_chat(chats, chat_id)
    return with_reset(view, reset)


async def _apply_pin(chats: Chats, chat: Mapping[str, Any], wanted: Mapping[str, Any]) -> bool | None:
    """Apply requested overrides to the coordinator, including explicit clears."""
    coordinator = await chats.engine.store.read(lambda conn: live_coordinator(conn, chat["id"]))
    if coordinator is None:
        return None
    session = await chats.engine.get_session(coordinator)
    if wanted.get("agent") and wanted["agent"] != session["agent"]:
        await chats.recycle_if_due(chat)
        return None
    changes = {k: wanted[k] for k in ("model", "effort") if k in wanted}
    if not changes:
        return None
    clear = tuple(k for k, value in changes.items() if value is None)
    result = await chats.engine.update(coordinator, **changes, clear=clear)
    return (result.get("effort_reset") or {}).get("applied")


# ── messages, hops, memory ───────────────────────────────────────────────────

async def messages(chats: Chats, chat_id: str, *, thread: str | None, after_seq: int, before_seq: int | None,
                   limit: int) -> list[dict[str, Any]]:
    """A page of the timeline or one thread; ``404 thread_deleted`` when the asked thread is deleted."""
    await chats.chat(chat_id)

    def page(conn) -> list[dict[str, Any]]:
        if thread is not None:
            deletion.refuse_deleted(conn, chat_id, thread)
        return rows.page_messages(conn, chat_id=chat_id, thread_ts=thread, timeline=thread is None,
                                  after_seq=after_seq, before_seq=before_seq, limit=limit)
    return await chats.engine.store.read(page)


async def hops(chats: Chats, chat_id: str, *, thread: str | None, after_seq: int, before_seq: int | None,
               limit: int) -> list[dict[str, Any]]:
    """A page of the chat's hops by seq: its own, its sessions', and those its hops caused; none of a deleted thread."""
    await chats.chat(chat_id)
    backwards = before_seq is not None and not after_seq

    def page(conn) -> list[dict[str, Any]]:
        if thread is not None:
            deletion.refuse_deleted(conn, chat_id, thread)
        found = conn.execute(
            f"SELECT {rows.HOP_COLUMNS} FROM hops h WHERE (chat_id = :chat OR from_session IN (SELECT id FROM "
            "sessions WHERE chat_id = :chat) OR to_session IN (SELECT id FROM sessions WHERE chat_id = :chat) "
            "OR cause IN (SELECT id FROM hops WHERE chat_id = :chat)) "
            f"AND (:thread IS NULL OR thread_ts = :thread) AND {rows.in_shown_thread('h')} "
            "AND seq > :after AND (:before IS NULL OR seq < :before) "
            f"ORDER BY seq {'DESC' if backwards else 'ASC'} "
            "LIMIT :limit", {"chat": chat_id, "thread": thread, "after": after_seq, "before": before_seq,
                             "limit": limit}).fetchall()
        return [rows.hop_view(r) for r in (reversed(found) if backwards else found)]
    return await chats.engine.store.read(page)


async def memory_files(chats: Chats, chat_id: str) -> list[dict[str, Any]]:
    await chats.chat(chat_id)
    return await asyncio.to_thread(memory.list_files, chat_id)


async def memory_file(chats: Chats, chat_id: str, path: str) -> dict[str, Any]:
    await chats.chat(chat_id)
    found = await asyncio.to_thread(memory.read, chat_id, path)
    if found["version"] == memory.NEW:
        raise ChatRefused("memory_not_found", f"This chat has no memory file {path!r}.", status=404)
    return found


# ── threads ──────────────────────────────────────────────────────────────────

def _threads(conn, chat_id: str, ts: str | None) -> list[dict[str, Any]]:
    if ts:
        deletion.refuse_deleted(conn, chat_id, ts)
    found = [rows.get_thread(conn, chat_id, ts)] if ts else rows.list_threads(conn, chat_id)
    found = [t for t in found if t is not None]
    sessions = [t["session_id"] for t in found]
    marks = ", ".join("?" * len(sessions)) or "NULL"
    agent_ms = dict(conn.execute(f"SELECT session_id, coalesce(sum(wall_ms), 0) FROM turns WHERE session_id IN "
                                 f"({marks}) GROUP BY session_id", sessions).fetchall())
    # A thread's work continued in another (``chats.continuation``): its links both ways.
    continued_in: dict[str, str] = {}
    continued_from: dict[str, str] = {}
    for old, new in conn.execute("SELECT json_extract(data, '$.from'), json_extract(data, '$.to') FROM events "
                                 "WHERE type = 'thread.continued' AND chat_id = ? ORDER BY seq", (chat_id,)):
        continued_in[old], continued_from[new] = new, old
    git = {t: json.loads(state) for t, state in conn.execute(
        "SELECT thread_ts, state FROM thread_git WHERE chat_id = ? AND (? IS NULL OR thread_ts = ?)",
        (chat_id, ts, ts)).fetchall()}
    return [{**t, "card": rows.latest_card(conn, chat_id, t["ts"], include_seq=True),
             "agent_ms": agent_ms.get(t["session_id"], 0),
             "continued_in": continued_in.get(t["ts"]), "continued_from": continued_from.get(t["ts"]),
             "git": git.get(t["ts"]), "can_delete": rows.deletable(conn, chat_id, t["ts"]),
             **_thread_pin(conn, chat_id, t["ts"])} for t in found]


def _thread_pin(conn, chat_id: str, ts: str) -> dict[str, Any]:
    pin = _pin(conn, "thread", thread_scope(chat_id, ts))
    return {"pin": _shown_pin(pin), "permission_mode": pin.get("permissions")}


async def list_threads(chats: Chats, chat_id: str, ts: str | None = None) -> list[dict[str, Any]]:
    await chats.chat(chat_id)
    found = await chats.engine.store.read(lambda conn: _threads(conn, chat_id, ts))
    live = await chats.engine.get_sessions(t["session_id"] for t in found)
    runs = await run_counts(chats.engine, [t["session_id"] for t in found], kinds=SUBAGENTS)
    return [{**t, "runs": runs[t["session_id"]], "pin": _labelled(chats, t["pin"], live.get(t["session_id"])),
             "busy": bool(live[t["session_id"]]["busy"]) if t["session_id"] in live else False,
             "session": {k: live[t["session_id"]][k] for k in ("state", "agent", "model", "effort", "effort_label",
                                                                "running", "live_runs", "paused", "busy", "waiting")}
             if t["session_id"] in live else None} for t in found]


def _labelled(chats: Chats, pin: Mapping[str, Any], session: Mapping[str, Any] | None) -> dict[str, Any]:
    """A thread's pin with its effort's CLI label (its session's agent's catalog), when it pins an effort."""
    if not pin.get("effort"):
        return dict(pin)
    agent = pin.get("agent") or (session or {}).get("agent")
    return {**pin, "effort_label": chats.engine.catalogs.label(agent, pin.get("model"), pin["effort"])}


async def _apply_permissions(chats: Chats, chat: Mapping[str, Any], thread_ts: str | None, *,
                             was: str | None) -> list[str]:
    """Give each thread the change covers the saved permission mode, read
    from the store, live or cold: for the chat (``thread_ts`` None) every
    thread with no mode of its own, else that thread. Coordinators and Try
    runs are never targets. One that can't switch says so in its thread and
    the rest go on. Returns the threads that failed; the caller holds
    ``permissions_lock`` and gives the setting it replaced (``was``) for the
    log line."""
    chat_id = chat["id"]

    def read(conn) -> list[tuple[str, str, str, str]]:
        project = chat_permissions(conn, chat_id)
        found = conn.execute(
            "SELECT t.ts, t.session_id, json_extract(s.spec, '$.permissions.mode'), i.permissions FROM threads t "
            "JOIN sessions s ON s.id = t.session_id "
            "LEFT JOIN intelligence i ON i.scope = 'thread' AND i.scope_id = t.chat_id || ':' || t.ts "
            "WHERE t.chat_id = ? AND (? IS NULL OR t.ts = ?) AND s.retired_at IS NULL AND s.role = 'thread' "
            "AND s.preset IN ('thread', 'job') ORDER BY t.ts", (chat_id, thread_ts, thread_ts)).fetchall()
        return [(ts, session_id, old, own or project or DEFAULT_SETTING) for ts, session_id, old, own in found
                if thread_ts is not None or own is None]
    targets, now = await chats.engine.store.read(lambda conn: (read(conn), _setting(conn, chat_id, thread_ts)))
    where = chat_id if thread_ts is None else f"{chat_id} thread {thread_ts}"
    log.info("storm: chat %s permission mode %s -> %s (%d threads)", where, was, now, len(targets))
    failed: list[str] = []
    for ts, session_id, old, setting in targets:
        try:
            await chats.engine.update(session_id, permission_mode=SETTING_TO_MODE[setting])
        except ServiceError as exc:
            failed.append(ts)
            log.warning("storm: thread %s kept %s: %s", ts, old, exc.message)
            said = f"Couldn't switch this thread to {PERMISSION_LABELS[setting]}: {exc.message}"
            await chats.engine.write(lambda w, ts=ts, said=said: rows.add_message(
                w, chat_id=chat_id, thread_ts=ts, author_kind="system", author_id="xo", text=said))
    return failed


def _setting(conn, chat_id: str, thread_ts: str | None) -> str | None:
    """The saved mode the change set: the chat's (Auto when unset), or the thread's own (None: the project's)."""
    if thread_ts is None:
        return chat_permissions(conn, chat_id) or DEFAULT_SETTING
    return _pin(conn, "thread", thread_scope(chat_id, thread_ts)).get("permissions")


async def get_thread(chats: Chats, chat_id: str, ts: str) -> dict[str, Any]:
    found = await list_threads(chats, chat_id, ts)
    if not found:
        raise ChatRefused("thread_not_found", f"There is no thread {ts!r} in this chat.", status=404)
    return found[0]


async def update_thread(chats: Chats, chat_id: str, ts: str, *, resolved: bool | None = None,
                        paused: bool | None = None, title: str | None = None, label: Any = UNSET,
                        intelligence: Mapping[str, Any] | None = None,
                        permission_mode: Any = UNSET) -> dict[str, Any]:
    chats.writable(await chats.chat(chat_id))
    thread = await get_thread(chats, chat_id, ts)
    engine, session_id = chats.engine, thread["session_id"]
    if paused is True:
        raise ChatRefused("bad_change", "XO pauses a thread itself (the loop breaker); send paused: false to resume "
                                        "it.")
    pin: dict[str, Any] = {}
    reset: Mapping[str, Any] | None = None
    if intelligence:
        agent = intelligence.get("agent")
        if agent and agent != (thread["session"] or {}).get("agent"):
            raise ChatRefused("agent_locked", "A thread's agent is fixed once it starts: its history is that agent's "
                                              "own transcript. Change its model or effort, or start a new thread.",
                              status=409)
        pin = {k: intelligence[k] for k in ("model", "effort") if intelligence.get(k)}

    def save(w: Writes) -> None:
        changes: dict[str, Any] = {}
        if title is not None:
            changes["title"] = title
        if label is not UNSET:
            changes["label"] = label
        current = rows.get_thread(w, chat_id, ts)["state"]
        if resolved is True and current != "resolved":
            changes.update(resolved_at=w.now)
        elif resolved is False and current == "resolved":
            changes.update(resolved_at=None)
        if changes:
            rows.update_thread(w, chat_id, ts, **changes)
        if changes.get("resolved_at"):
            chats.thread_resolved(w, chat_id, ts)
        if pin:
            _set_pin(w, "thread", thread_scope(chat_id, ts), **pin)
        if reset is not None and reset.get("applied"):
            rows.add_message(w, chat_id=chat_id, thread_ts=ts, author_kind="system", author_id="xo",
                             text=reset["why"])
        if permission_mode is not UNSET:
            _set_pin(w, "thread", thread_scope(chat_id, ts), permissions=permission_mode)
            # A row left holding nothing goes, so the thread reads as it did before it had a mode of its own.
            w.execute("DELETE FROM intelligence WHERE scope = 'thread' AND scope_id = ? AND agent IS NULL AND "
                      "model IS NULL AND effort IS NULL AND routing IS NULL AND permissions IS NULL",
                      (thread_scope(chat_id, ts),))
    if pin:
        # Persist the overrides the session will use next turn.
        running = await engine.update(session_id, **pin)
        reset = running.get("effort_reset")
        if "model" in pin:
            alias = running["model"] is not None and running["model"] != pin["model"]   # an old id, at its level
            pin["model"] = running["model"]
            if running["effort"] is None or reset or alias:
                pin["effort"] = running["effort"]
    async with (chats.permissions_lock(chat_id) if permission_mode is not UNSET else contextlib.nullcontext()):
        was = await engine.store.read(lambda conn: _setting(conn, chat_id, ts)) \
            if permission_mode is not UNSET else None
        await engine.write(save)
        if permission_mode is not UNSET:
            await _apply_permissions(chats, await chats.chat(chat_id), ts, was=was)
    if paused is False:
        # The rule for the loop breaker's pause (w2-w3 design §6): the person's explicit resume, as here, or
        # their own message in that thread lifts it; nothing else does.
        await engine.resume(session_id)
    return with_reset(await get_thread(chats, chat_id, ts), reset)


def with_reset(view: dict[str, Any], reset: Mapping[str, Any] | None) -> dict[str, Any]:
    """A chat's or thread's view after a pin change, saying when a kept effort the new model lacks was reset."""
    return {**view, "effort_reset": reset} if reset is not None else view
