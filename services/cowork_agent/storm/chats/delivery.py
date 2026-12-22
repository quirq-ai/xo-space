"""Delivering the person's message (design ch 11 §2, §3, §7.4; sedc 09 #12).

* **In a thread:** straight to the thread's session (wake ``msg:<id>``,
  ``now``). A reply in a resolved thread reopens it, and one in a paused
  thread resumes it (§0.50): the thread goes back to ``working``.
* **The founder's holds:** the message lifts the founder's stop or pause on
  exactly the scope it was written to (the thread, or the chat's
  coordinator for a timeline message), in the transaction that stores it
  (``control.founder.own_message``). One on the chat or the Space still
  holds, and the message waits there until Resume. The loop breaker's pause
  (``sessions.paused``) is lifted only by the person's own message in that
  thread or timeline, or by an explicit resume: each place that lifts it
  says so.
* **On a timeline:** to the chat's router. ``agent``: the coordinator gets
  it. ``decision``: the decision model classifies it and routes it on the
  coordinator's behalf through the comms tools; whatever it doesn't route
  goes to the coordinator with a note saying why. ``off``: refused.
* **Tagged projects** (``@name`` in the Workspace chat): XO forwards the
  message to each of them itself, in either mode and with no model asked,
  then the coordinator gets it with a note saying who has it, and replies.

The message, its event and its wake are one transaction (ch 08 §3); with a
decision model or tags, the wake's place is taken by a pending
``router_decisions`` row, settled when the routing is done. At boot, one a
restart cut short is finished: a model's goes to the coordinator, and tags
are forwarded to the projects still without the message. A retried POST with
the same ``client_id`` stores one message and routes it once. Posting into a
project or a thread skips the levels above it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Mapping, Sequence

from services.cowork_agent.storm.chats import ChatRefused, Chats, describe_project, project_folders, router, rows
from services.cowork_agent.storm.chats import attachments, deletion, envelope, tags
from services.cowork_agent.storm.comms import calls
from services.cowork_agent.storm.comms.handlers import HANDLERS
from services.cowork_agent.storm.control import founder
from services.cowork_agent.storm.engine import Engine, SessionRefused, Wake, Writes
from services.cowork_agent.storm.engine.catalog import Catalog
from services.cowork_agent.storm.records import ledger, tasks

log = logging.getLogger(__name__)

OWNER = "owner"
#: What the timeline says when a message reached no one.
UNDELIVERED = "This message reached no one: {why}. Send it again once that is fixed."
#: The same when the projects it tagged have it, but the coordinator can't reply.
UNANSWERED = "This message reached {projects}, but the Workspace coordinator can't reply: {why}."
#: Who routed a message whose tags XO followed (``router_decisions.decided_by``).
TAGS = "tags"
#: What the coordinator reads with a message whose tags XO followed.
FORWARDED = ("The owner tagged projects, and XO has already sent this message to {projects}. Their outcomes come back "
             "to you. Reply to the owner here once, and don't forward it to them again.")
NOT_FORWARDED = "XO could not send it to {project}: {why}"
#: What a decision model sends a thread it starts (ch 11 §7.1).
ROUTED_BRIEF = "Routed by {provider}: the owner's message is attached; do what it asks."


def _owner_wake(chat: Mapping[str, Any], message: Mapping[str, Any], *, typed: str | None = None,
                note: str | None = None, images: bool = False, steer: bool = False):
    """The wake for the person's message, built in the transaction that
    stored it. The envelope quotes the stored row with the text as the person
    ``typed`` it, when known (§0.112): the session they sent it to gets their
    words, secrets included, and once the wake is consumed or dropped its
    envelope becomes the one quoting the stored, redacted row (``kept``).
    Relays and citations quote the stored row, so a secret reaches only that
    session. ``images``: the session does the work (a thread), so the
    message's images go as image input too; a coordinator gets their paths.
    ``steer``: the message joins the session's running turn where its
    runtime steers (else it waits for the next turn), as the owner's word to
    a working thread should (mixed-runtime decision 7)."""
    shown = attachments.image_paths(attachments.chat_folder(chat), message["extra"].get("attachments") or ()) \
        if images else ()

    def build(w: Writes) -> Wake:
        def quoting(row: Mapping[str, Any]) -> str:
            return envelope.wake(reason="mention", chat=chat, trigger=row, now=w.now,
                                 thread_ts=message["thread_ts"], system_note=note)
        kept = quoting(message)
        text = quoting({**message, "text": typed}) if typed is not None else kept
        return Wake(id=_wake_id(message), priority="now", reason="message", origin="person", text=text, kept=kept,
                    images=shown, delivery="add" if steer else None)
    return build


def _wake_id(message: Mapping[str, Any]) -> str:
    return f"msg:{message['id']}"


async def post(chats: Chats, chat_id: str, *, text: str, thread_ts: str | None, client_id: str,
               attachment_ids: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    chat = await chats.chat(chat_id)
    chats.writable(chat)
    files = await asyncio.to_thread(attachments.resolve, attachments.chat_folder(chat), attachment_ids) \
        if attachment_ids else []
    extra = {"attachments": files} if files else None
    if thread_ts:
        return await _to_thread(chats, chat, text=text, ts=thread_ts, client_id=client_id, extra=extra)
    return await _to_timeline(chats, chat, text=text, client_id=client_id, extra=extra)


async def _to_thread(chats: Chats, chat: Mapping[str, Any], *, text: str, ts: str, client_id: str,
                     extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    engine = chats.engine

    def known(conn) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
        row = conn.execute(f"SELECT {rows.MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND client_id = ?",
                           (chat["id"], client_id)).fetchone()
        message = rows.message_view(row) if row else None
        wake = message and conn.execute("SELECT state FROM wakes WHERE id = ?", (_wake_id(message),)).fetchone()
        return rows.get_thread(conn, chat["id"], ts), message, wake[0] if wake else None
    thread, retried, wake_state = await engine.store.read(known)
    if retried is not None:
        # Stored and delivered the first time (its reopen was in that
        # transaction). Its wake can't stand in for this check: the retention
        # prune removes a consumed wake after 30 days, and the same wake id
        # would then run the message again. What the first POST may not have
        # finished is the resume: while its message still waits to run, the
        # retry resumes the session. Only this thread's: a client_id is unique
        # in the chat, so the stored message may be another thread's.
        if thread is not None and retried["thread_ts"] == ts and wake_state in ("queued", "requeued"):
            await _resume_if_paused(engine, thread["session_id"])     # the person's own message, retried
        return retried
    if thread is None:
        raise ChatRefused("thread_not_found", f"There is no thread {ts!r} in this chat.", status=404)
    await engine.store.read(lambda conn: deletion.refuse_deleted(conn, chat["id"], ts))
    stored: dict[str, Any] = {}

    def store(w: Writes) -> None:
        stored.update(rows.add_message(w, chat_id=chat["id"], thread_ts=ts, author_kind="owner", author_id=OWNER,
                                       text=text, client_id=client_id, extra=extra))
        task = tasks.of_thread(w, chat["id"], ts)
        if task is not None and task.state != "open":       # the founder's own message reopens its task
            tasks.move(w, task, state="open", actor=ledger.FOUNDER)
        founder.own_message(w, ("thread", f"{chat['id']}/{ts}"), ("session", thread["session_id"]))

    def reopen(w: Writes) -> None:
        # After the wake, in its transaction: the reopen's ``thread`` event
        # carries the derived state, which then sees the queued message
        # (``waiting``), never a reopened task with nothing pending
        # (``stalled``, shown as needs_reply from the last card).
        if rows.get_thread(w, chat["id"], ts)["resolved_at"]:
            rows.update_thread(w, chat["id"], ts, resolved_at=None)
    await engine.deliver(thread["session_id"],
                         lambda w: _owner_wake(chat, stored, typed=text, images=True, steer=True)(w),
                         also=store, then=reopen)
    await _resume_if_paused(engine, thread["session_id"])         # the person's own message in that thread
    return stored


async def _resume_if_paused(engine: Engine, session_id: str) -> None:
    """A person's message in a paused thread, or on the timeline of a paused
    coordinator, resumes its session (§0.50). The rule for the loop
    breaker's pause (w2-w3 design §6): only the person's own message in that
    scope, or an explicit resume, lifts it; every caller here delivers the
    person's own message to that session."""
    if (await engine.get_session(session_id))["paused"]:
        await engine.resume(session_id)


async def _to_timeline(chats: Chats, chat: Mapping[str, Any], *, text: str, client_id: str,
                       extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    engine = chats.engine

    def known(conn) -> tuple[dict[str, Any], dict[str, Any] | None, tuple[str, str] | None]:
        row = conn.execute(f"SELECT {rows.MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND client_id = ?",
                           (chat["id"], client_id)).fetchone()
        message = rows.message_view(row) if row else None
        wake = message and conn.execute("SELECT session_id, state FROM wakes WHERE id = ?",
                                        (_wake_id(message),)).fetchone()
        return router.effective(conn, chat["id"]), message, wake
    routing, retried, wake = await engine.store.read(known)
    if retried is not None:
        # Stored and routed the first time. As in a thread, what the first
        # POST may not have finished is the resume: while its message still
        # waits to run, the retry resumes the coordinator it went to.
        if wake and wake[1] in ("queued", "requeued"):
            await _resume_if_paused(engine, wake[0])       # the person's own message, retried
        return retried
    if routing["mode"] == router.OFF:
        raise router.RouterRefused("router_off", "The router is off, so this chat takes no new messages. Turn it on "
                                                 "with PUT /api/chat/router.", status=409)
    names = await asyncio.to_thread(tags.project_names) if chat["kind"] == rows.WORKSPACE and "@" in text else {}
    tagged = tags.tagged(text, names)
    router_of = TAGS if tagged else routing["decision_model"] if routing["mode"] == router.DECISION else None
    stored: dict[str, Any] = {}
    pending: list[str] = []

    def store(w: Writes) -> None:
        row = w.execute(f"SELECT {rows.MESSAGE_COLUMNS} FROM messages WHERE chat_id = ? AND client_id = ?",
                        (chat["id"], client_id)).fetchone()
        if row is not None:                     # an overlapping retry stored it first, and routes it
            stored.update(rows.message_view(row))
            return
        stored.update(rows.add_message(w, chat_id=chat["id"], author_kind="owner", author_id=OWNER, text=text,
                                       client_id=client_id, extra=extra))
        founder.own_message(w, ("coordinator", chat["id"]))
        if router_of:
            route = {**router.PENDING, "tagged": tagged} if tagged else router.PENDING
            pending.append(router.record(w, chat_id=chat["id"], message_id=stored["id"], decided_by=router_of,
                                         route=route))
    if router_of:
        await engine.write(store)
        if pending:
            work = _forward_tagged(chats, chat, dict(stored), tagged, pending[0], typed=text) if tagged else \
                _route_with_model(chats, chat, dict(stored), routing, pending[0], typed=text)
            chats.spawn(work, f"route:{stored['id']}")
        return stored
    await to_coordinator(chats, chat, stored, also=store, typed=text)
    return stored


async def to_coordinator(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any], *,
                         also=None, note: str | None = None, typed: str | None = None) -> None:
    """Wake the chat's coordinator with the person's message (stored by
    ``also`` in the same transaction, or already), as they ``typed`` it when
    known. A coordinator retired meanwhile hands it to its successor."""
    wake = _owner_wake(chat, message, typed=typed, note=note)
    for _attempt in range(2):
        coordinator = await chats.with_coordinator(chat, lambda w, session_id: session_id)
        try:
            await chats.engine.deliver(coordinator, lambda w: wake(w), also=also)
        except SessionRefused as exc:
            if exc.code != "session_retired":
                raise
        else:
            # A paused coordinator has no thread to resume and no one above it
            # to start a fresh one: the person's message is what lifts the pause.
            # Every caller hands it the person's own timeline message (also one a
            # decision model routed, or a restart cut short).
            await _resume_if_paused(chats.engine, coordinator)
            return
    raise ChatRefused("coordinator_busy", "This chat's coordinator was just replaced; send the message again.",
                      status=409)


async def as_coordinator(chats: Chats, chat: Mapping[str, Any], decision: str, tool: str, *,
                         unchosen: str | None = None, **arguments: Any) -> dict[str, Any]:
    """A comms call made on the coordinator's behalf by the router decision
    ``decision`` (a decision model's routing, ch 11 §3.1): recorded as the
    coordinator's, through the same tool and its checks; its hops point to
    the decision (§16.2). ``unchosen``: why a thread it starts has no model
    and effort of the decision's choosing."""
    coordinator = await chats.with_coordinator(chat, lambda w, session_id: session_id)
    caller = await calls.caller_of(chats.engine, coordinator, decision=decision, unchosen=unchosen)
    return await calls.call(chats, caller, tool, arguments, HANDLERS)


async def recover(chats: Chats) -> None:
    """At boot: a decision model's routing a restart cut short goes to the
    coordinator, with what it had done already (its hops point to it); a
    tagged message's is finished."""
    engine = chats.engine
    cut = await engine.store.read(lambda conn: conn.execute(
        "SELECT d.id, d.chat_id, d.decided_by, d.message_id, (SELECT count(*) FROM hops h WHERE h.cause = d.id), "
        "json_extract(d.route, '$.tagged') FROM router_decisions d WHERE json_extract(d.route, '$.pending') "
        "ORDER BY d.created_at").fetchall())
    for decision, chat_id, provider, message_id, hops, tagged in cut:
        try:
            chat = await chats.chat(chat_id)
            message = await engine.store.read(lambda conn: rows.get_message(conn, message_id))
        except Exception:  # noqa: BLE001 - one chat's failure must not keep the others' messages back
            log.exception("storm chats: message %s, cut short by a restart, can't be read", message_id)
            continue
        if tagged:
            await _forward_tagged(chats, chat, message, json.loads(tagged), decision)
            continue
        route = {"provider": provider, "actions": [], "escalated_from": provider,
                 "reasons": ["the server restarted while it routed this message"]}
        done = (f"; it had already made {hops} hand-off(s), listed in this chat's hops with cause {decision}, so "
                "check them before acting again") if hops else ""
        await hand_over(chats, chat, message, decision, route,
                        note=f"The server restarted while the {provider} decision model was routing this "
                             f"message{done}.")


async def _forward_tagged(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any], tagged: Sequence[str],
                          decision: str, *, typed: str | None = None) -> None:
    """Forward the owner's message to each project it tags, then wake the
    coordinator with who has it and who couldn't. One project's failure keeps
    it from no other. Who has it is read from the hops this ``decision``
    caused, so a restart part-way forwards to the others only."""
    def reached(conn) -> set[str]:
        return {name for (name,) in conn.execute("SELECT c.project_name FROM hops h JOIN chats c ON c.id = h.chat_id "
                                                 "WHERE h.cause = ?", (decision,))}
    already = await chats.engine.store.read(reached)
    waiting = [name for name in tagged if name not in already]
    results = await asyncio.gather(*(_forward(chats, chat, message, decision, name, tagged) for name in waiting),
                                   return_exceptions=True)
    have = await chats.engine.store.read(reached)
    got = [name for name in tagged if name in have]
    failed = [NOT_FORWARDED.format(project=name, why=getattr(result, "message", None) or type(result).__name__)
              for name, result in zip(waiting, results) if name not in have]
    route = {"provider": TAGS, "actions": [{"kind": "forward", "project": name} for name in got], "reasons": failed}
    note = " ".join([*([FORWARDED.format(projects=", ".join(got))] if got else []), *failed])
    await hand_over(chats, chat, message, decision, route, note=note, typed=typed, reached=got)


async def _forward(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any], decision: str, name: str,
                   among: Sequence[str]) -> None:
    """Forward the owner's message to the project ``name``, one ``among``
    those that get it."""
    scope = (f"The owner's message concerns several projects ({', '.join(among)}); each got the same message. "
             "Act only on the part that concerns this project.") if len(among) > 1 else None
    await as_coordinator(chats, chat, decision, "forward_to_project", project=name,
                         context_message_ids=[message["id"]], **({"note": scope} if scope else {}))


async def _route_with_model(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any],
                            routing: Mapping[str, Any], decision: str, *, typed: str) -> None:
    """Classify the message with the chosen decision model and route it;
    anything it doesn't route goes to the coordinator, with why (D12). The
    pending ``decision`` is settled with the route, in the transaction that
    wakes the coordinator when it routed nothing.

    The decision model, a third party, reads the stored (redacted) text.
    What it routes goes on as citations of the stored row; only the
    coordinator it hands the message to gets it as the person ``typed`` it."""
    engine = chats.engine
    provider = routing["decision_model"]
    try:
        chosen = await engine.store.read(lambda conn: router.read_setting(conn, router.MODELS_KEY, {}))
        threads = await engine.store.read(lambda conn: rows.list_threads(conn, chat["id"]))
        names = await asyncio.to_thread(project_folders) if chat["kind"] == rows.WORKSPACE else []
        projects = await asyncio.to_thread(lambda: {n: describe_project(n) or n for n in names})
        catalog = await _thread_catalog(chats) if chat["kind"] == rows.PROJECT else None
        route = await router.classify(provider=provider, model=(chosen.get(provider) or {}).get("model") or provider,
                                      kind=chat["kind"], text=attachments.routing_text(message), threads=threads, projects=projects,
                                      threshold=routing["abstain_below"], catalog=catalog)
    except Exception as exc:  # noqa: BLE001 - whatever failed, the coordinator still gets the message
        log.exception("storm chats: the %s decision model failed on message %s", provider, message["id"])
        route = {"provider": provider, "actions": [], "reasons": [f"it failed ({type(exc).__name__})"]}
    applied = False
    try:
        applied = await _apply(chats, chat, message, route, decision)
    except Exception as exc:  # noqa: BLE001 - what it didn't apply goes to the coordinator
        if not isinstance(exc, calls.CommsError):
            log.exception("storm chats: applying the %s decision on message %s failed", provider, message["id"])
        route["reasons"].append(f"could not apply: {getattr(exc, 'message', None) or type(exc).__name__}")
    if applied:
        await engine.write(lambda w: router.settle(w, decision, route))
        return
    route["escalated_from"] = provider
    why = "; ".join(route["reasons"]) or "it routed nothing"
    await hand_over(chats, chat, message, decision, route,
                    note=f"The {provider} decision model handed this message to you ({why}).", typed=typed)


async def _thread_catalog(chats: Chats) -> Catalog | None:
    """What a new thread's model and effort are chosen from; None when it
    can't be read within ``CATALOG_WAIT_S`` (the model isn't asked, and a
    thread it starts runs on the default, saying why). Bounded so a cold
    models probe never holds the person's message back for a minute."""
    try:
        return await chats.thread_catalog(bounded=True)
    except ChatRefused as exc:
        log.warning("storm chats: no catalog for a decision model's thread setup (%s): %s", exc.code, exc.message)
        return None


async def hand_over(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any], decision: str,
                    route: dict[str, Any], *, note: str, typed: str | None = None,
                    reached: Sequence[str] = ()) -> None:
    """Settle the decision and wake the coordinator with the message, in one
    transaction. When the coordinator can't take it (it can't start), the
    decision says so and the timeline tells the person (the POST answered
    long ago), naming the projects it ``reached``. After a restart
    (``recover``) only the stored row is left, so the coordinator reads it
    redacted."""
    try:
        await to_coordinator(chats, chat, message, also=lambda w: router.settle(w, decision, route), note=note,
                             typed=typed)
    except Exception as exc:  # noqa: BLE001 - the person must hear that the message reached no one
        log.exception("storm chats: handing message %s to its coordinator failed", message["id"])
        why = getattr(exc, "message", None) or type(exc).__name__
        route["reasons"].append(f"the coordinator could not take it: {why}")
        why = why.rstrip(".")
        said = UNANSWERED.format(projects=", ".join(reached), why=why) if reached else UNDELIVERED.format(why=why)

        def say(w: Writes) -> None:
            router.settle(w, decision, route)
            rows.add_message(w, chat_id=chat["id"], author_kind="system", author_id="xo",
                             text=said, reply_to=message["id"])
        await chats.engine.write(say)


async def _apply(chats: Chats, chat: Mapping[str, Any], message: Mapping[str, Any], route: Mapping[str, Any],
                 decision: str) -> bool:
    actions = route["actions"]
    if not actions:
        return False
    provider = route["provider"]
    if chat["kind"] == rows.WORKSPACE:
        names = [a["project"] for a in actions]
        for name in names:
            await _forward(chats, chat, message, decision, name, names)
        await as_coordinator(chats, chat, decision, "post_message", text=f"Sent to {', '.join(names)}.")
        return True
    action = actions[0]
    if action["kind"] == "start_thread":
        started = await as_coordinator(chats, chat, decision, "create_task", message_id=message["id"],
                                       title=router.title_from(attachments.routing_text(message)),
                                       instructions=ROUTED_BRIEF.format(provider=provider),
                                       project_ack="On it, starting a thread.", unchosen=action.pop("unchosen", None),
                                       **action.get("setup", {}))
        if started.get("note"):
            action["note"] = started["note"]        # the decision row says why it runs on the default
        return True
    thread = await chats.engine.store.read(lambda conn: rows.get_thread(conn, chat["id"], action["thread_id"]))
    await as_coordinator(chats, chat, decision, "message_thread", thread_id=action["thread_id"],
                         context_message_ids=[message["id"]])
    await as_coordinator(chats, chat, decision, "post_message",
                         text=f"Sent to [{thread['title'] if thread else 'its thread'}](#{action['thread_id']}).")
    return True
