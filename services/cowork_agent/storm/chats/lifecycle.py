"""What the conversation does when its sessions move (design ch 11 §5, §6.2,
§7.3, §16.2): an engine ``Listener`` that hears the store's commits and the
runtime's ``SessionIdle``, and acts on them in tasks it owns, one session at
a time.

* **An input ends** when the CLI says it has nothing left to do
  (``SessionIdle``: claude may give two results for one input, a worker
  finishing wakes the second), or when its process ends without saying so (a
  crash). Its turns are those finished since the last ``input.ended``; turns
  whose wakes went back to the queue are dropped from it (the input runs
  again). Then, in one transaction with ``input.ended``:
  - **the reply gate** (§5): visible output is a comms call. Over the calls
    its own turns made, a terminal or routing call, an ``ask`` that hands
    work on or blocks on the founder, or a ``propose_project`` answers it.
    None, and no turn failed or was stopped: the gate text goes in once;
    none after the gate: ``turn.unanswered``. Plain chat has no gate;
  - a thread's **card** and state (rule-based, ``cards.py``). A failed
    input wakes its project coordinator (a **status** hop with a ``later``
    wake): a failure is a fact it must act on. So does an input its
    coordinator started (a brief, a follow-up or an answer) that leaves the
    thread stalled with its task open, once per input (``idle:<hop>``).
    Any other input wakes no one; when the thread replied, reported or
    submitted a result, the hops its coordinator sent down and it took are
    answered, and the coordinator reads what it did at its next turn
    (``digest.py``). A result wakes the coordinator itself (``comms/work.py``);
  - a coordinator's **routing decision** is recorded (``router_decisions``,
    the agent as provider); then it is **recycled** if due.
* **A turn starts:** the hops whose wakes it took are ``delivered``.
* **A session is paused or resumed** (the loop breaker, the person): its
  thread's state follows.
* **At boot** (``recover``), an input that ended while nothing listened is
  judged.

No polling: everything here is driven by the commits and the runtime's events.
"""

from __future__ import annotations

import asyncio
import json
import logging
from functools import partial
from typing import Any, Awaitable, Callable, Mapping, Sequence

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.chats import cards, envelope, requests, router, rows
from services.cowork_agent.storm.chats import live_coordinator
from services.cowork_agent.storm.comms import tools
from services.cowork_agent.storm.engine import Wake, Writes
from services.cowork_agent.storm.engine.session import TURN_ENDED
from services.cowork_agent.storm.records import tasks, timers
from services.cowork_agent.storm.store import StoredEvent

log = logging.getLogger(__name__)

GATE_REASON = "reply-gate"
GATE_TEXT = ("[xo-reply-gate] Your last turn ended without a terminal xo_comms tool call, so nothing reached anyone: "
             "plain text is not delivered. Call the right xo_comms tool now ({tools}), or no_reply_needed if no "
             "reply is warranted.")
#: The reply gate's words for a forward of the owner's request that told the owner nothing.
ACK_TEXT = ("[xo-reply-gate] You forwarded the owner's request to a project but told the owner nothing: your plain "
            "text is not delivered. Tell them now with post_message, in a few lines: where it went, what you asked "
            "for, and what happens next.")
#: Turn ends that mean the input was not the agent's to answer. A turn the
#: engine cut after the agent's own ``no_reply_needed`` (stopped by
#: ``TURN_ENDED``) is the agent ending it: read as finished.
NOT_ANSWERABLE = ("stopped", "interrupted")
GATED_ROLES = ("workspace-coordinator", "project-coordinator", "thread")
#: Every status wake names its thread, and how to answer it (titles repeat).
STATUS_FROM = "From thread “{title}” ({ts}); to answer it, message_thread with thread_id {ts}."
#: With a status wake that carries the owner's own messages in the thread.
STATUS_NOTE = ("The owner wrote the messages above in the thread itself, to its agent: they are the owner's "
               "instructions for that thread, and what the thread did follows them.")
#: A process ended: an input it didn't finish with ``SessionIdle`` ends here.
ENDED = ("cold", "parked")
#: A process on an input (the engine's state until its ``SessionIdle``): that input's end judges it.
WORKING = ("starting", "running", "waiting_on_person", "stopping")
#: A thread's calls that report back up the line, as a reply does.
REPORTS = ("report", "submit_result")
#: A thread's calls the owner sees (an ``ask`` to the founder too): what answers the owner's words.
OWNER_ANSWERS = ("reply", "react", "no_reply_needed", "share_files")
#: The reply gate's words when the owner's words reached a thread and none of its calls reached the owner.
OWED_TEXT = ("[xo-reply-gate] The owner is waiting on “{quote}”, and none of your calls reached them: submit_result, "
             "report and update_status don't. Answer them now with reply (where things stand is enough if you're "
             "still working), or no_reply_needed if nothing is owed.")


class Lifecycle:
    def __init__(self, chats: Any) -> None:
        self.chats = chats
        self._locks: dict[str, asyncio.Lock] = {}

    # ── the engine's Listener ────────────────────────────────────────────

    def committed(self, events: Sequence[StoredEvent]) -> None:
        for event in events:
            if event.session_id is None or event.type not in ("session", "turn.started"):
                continue
            if event.type == "turn.started":
                self._spawn(partial(self._delivered, event.session_id, event.turn_id), event.session_id, event.seq)
            elif event.data.get("reason") in ("paused", "resumed"):
                continue                # no input ended; its thread's state is read from the session's row
            elif event.data.get("status") in ENDED:
                self._spawn(partial(self._input_ended, event.session_id), event.session_id, event.seq)

    def ephemeral(self, event: Any, epoch: int) -> None:
        if isinstance(event, c.SessionIdle):
            self._spawn(partial(self._input_ended, event.session), event.session, f"idle:{event.seq}")

    def _spawn(self, work: Callable[[], Awaitable[None]], session_id: str, name: Any) -> None:
        async def serial() -> None:
            async with self._locks.setdefault(session_id, asyncio.Lock()):
                await work()
        self.chats.spawn(serial(), f"{session_id}:{name}")

    async def recover(self) -> None:
        """At boot: inputs that ended while nothing listened (the server
        stopped before it judged them, or their process ended with no retry
        coming) are judged now. A session with wakes still to run is left to
        that run's own end, and so is one whose process is already working
        on an input when its turn to be judged comes: its ``SessionIdle``
        judges it (between an input's turns, its first result is not its end)."""
        marks = ", ".join("?" * len(GATED_ROLES))

        def unjudged(conn) -> list[str]:
            return [sid for (sid,) in conn.execute(
                f"SELECT s.id FROM sessions s WHERE s.retired_at IS NULL AND s.role IN ({marks}) AND EXISTS ("
                "SELECT 1 FROM events f WHERE f.session_id = s.id AND f.type = 'turn.finished' AND f.seq > coalesce(("
                "SELECT json_extract(i.data, '$.through') FROM events i WHERE i.session_id = s.id "
                "AND i.type = 'input.ended' ORDER BY i.seq DESC LIMIT 1), 0)) AND NOT EXISTS ("
                "SELECT 1 FROM wakes k WHERE k.session_id = s.id AND k.state IN ('queued', 'taken'))", GATED_ROLES)]
        for session_id in await self.chats.engine.store.read(unjudged):
            self._spawn(partial(self._input_ended, session_id, unheard=True), session_id, "recover")

    # ── an input ended ───────────────────────────────────────────────────

    async def _input_ended(self, session_id: str, *, unheard: bool = False) -> None:
        engine = self.chats.engine
        found = await engine.store.read(lambda conn: _input(conn, session_id, unheard=unheard))
        if found is None:
            return
        await self._delivered(session_id, None, turns=[t["id"] for t in found["turns"]])
        role = found["role"]
        statuses = {t["status"] for t in found["turns"]}
        failed, stopped = "failed" in statuses, bool(statuses & set(NOT_ANSWERABLE)) or found["stopped"]
        last = found["turns"][-1]["id"]
        if not found["answered"] and not failed and not stopped:
            # A retired session takes no more input: no gate, it is unanswered.
            if GATE_REASON not in found["reasons"] and not found["retired"]:
                await engine.write(lambda w: (_ended(w, found), self._gate(w, found, last)))
                return
            if not found["nudged"]:     # a silent answer to the owner nudge: the input before it was answered
                failed = True
                found["unanswered"] = True
        if role == "thread":
            # The card: stopped is the input's last turn, or a Stop after it; a thread that handed a question
            # to its coordinator is waiting on it, whatever its checklist says.
            stopped_last = found["turns"][-1]["status"] in NOT_ANSWERABLE or found["stopped"]
            nudge = (bool(found["owed"]) and not failed and not stopped and GATE_REASON not in found["reasons"]
                     and not found["retired"])
            await self._thread_input(found, failed=failed, stopped=stopped_last,
                                     waiting=any(_hands_on(c) for c in found["calls"]),
                                     turn_id=last, nudge=nudge)
        else:
            await engine.write(lambda w: (_ended(w, found), _decisions(w, found), _settle_asks(w, found),
                                          _requests(w, found, failed=failed or stopped),
                                          self._unacked(w, found, last, failed=failed or stopped)))
            if not found["retired"]:
                await self.chats.recycle_if_due(await self.chats.chat(found["chat_id"]))

    @staticmethod
    def _gate(w: Writes, found: Mapping[str, Any], turn_id: str) -> None:
        text = (OWED_TEXT.format(quote=_quote(found["owed"]["text"])) if found.get("owed")
                else GATE_TEXT.format(tools=", ".join(tools.terminal_tools(found["role"]))))
        w.wake(found["session_id"], Wake(id=f"gate:{turn_id}", text=text, priority="now", reason=GATE_REASON,
                                         origin="system"))

    @staticmethod
    def _unacked(w: Writes, found: Mapping[str, Any], turn_id: str, *, failed: bool) -> None:
        """The workspace coordinator forwarded the owner's request and said
        nothing to the owner (no ``ack``, no post): ask it once to, as the
        reply gate does (its explanations are otherwise plain text, never
        delivered)."""
        if found["role"] != "workspace-coordinator" or failed or found["retired"] or GATE_REASON in found["reasons"]:
            return
        made = [c.get("hop_id") for c in found["calls"]
                if c.get("ok") and c.get("tool") == "forward_to_project" and c.get("hop_id")]
        if not made or not any(requests.get(w, hop_id) for hop_id in made):
            return
        if w.execute("SELECT 1 FROM messages WHERE author_session_id = ? AND chat_id = ? AND seq > ? AND seq <= ? "
                     "LIMIT 1", (found["session_id"], found["chat_id"], found["since"], found["through"])).fetchone():
            return
        w.wake(found["session_id"], Wake(id=f"gate:{turn_id}", text=ACK_TEXT, priority="now", reason=GATE_REASON,
                                         origin="system"))

    async def _thread_input(self, found: Mapping[str, Any], *, failed: bool, stopped: bool, waiting: bool,
                            turn_id: str, nudge: bool = False) -> None:
        chat_id, ts = found["chat_id"], found["thread_ts"]
        error = found["errors"][-1] if found["errors"] else None

        def apply(w: Writes) -> None:
            _ended(w, found)
            thread = rows.get_thread(w, chat_id, ts)
            if thread is None:
                return
            gone = rows.deleted(w, chat_id, ts)
            if gone is not None and gone[1] is not None:
                return                  # purged: its session's retirement ends no input worth a card
            items = w.execute("SELECT title, blocking FROM review_items WHERE chat_id = ? AND thread_ts = ? "
                              "AND state = 'open' ORDER BY seq", (chat_id, ts)).fetchall()
            card = cards.card(thread=thread, replies=found["replies"], failed=failed, error=error,
                              oldest_open_item=items[0][0] if items else None, stopped=stopped, waiting=waiting)
            seq = w.append("card", {"ts": ts, "card": card}, chat_id=chat_id, thread_ts=ts,
                           session_id=found["session_id"], turn_id=turn_id)
            w.execute("INSERT INTO cards (chat_id, thread_ts, seq, card, created_at) VALUES (?, ?, ?, json(?), ?)",
                      (chat_id, ts, seq, json.dumps(card), w.now))
            rows.touch_thread(w, chat_id, ts)
            if card["state"] == "failed":
                if timers.run_setting(w, thread.get("job"), "on_failure") != "silent":
                    _status(w, found, thread, card, turn_id)
                return
            if found["replies"] or any(c.get("ok") and c.get("tool") in REPORTS for c in found["calls"]):
                coordinator = live_coordinator(w, chat_id)
                if coordinator is not None:
                    rows.answer_taken(w, sender=coordinator, receiver=found["session_id"])
            if not stopped:
                _idle(w, found)
            if nudge:                   # after _idle, which reads a queued wake as the thread still working
                self._gate(w, found, turn_id)       # the owner's words went unanswered: once, on top of the usual end
        await self.chats.engine.write(apply)

    # ── a turn started, a session paused ─────────────────────────────────

    async def _delivered(self, session_id: str, turn_id: str | None, *, turns: Sequence[str] = ()) -> None:
        """The hops whose wakes a turn took are delivered (ch 11 §16.2)."""
        taken = [turn_id] if turn_id else list(turns)
        if not taken:
            return

        def mark(w: Writes) -> None:
            marks = ", ".join("?" * len(taken))
            for (hop_id,) in w.execute(
                    f"SELECT h.id FROM hops h JOIN wakes k ON k.id = h.wake_id WHERE k.turn_id IN ({marks}) "
                    "AND h.state = 'sent'", taken).fetchall():
                rows.set_hop_state(w, hop_id, "delivered")
        await self.chats.engine.write(mark)


def _input(conn, session_id: str, *, unheard: bool = False) -> dict[str, Any] | None:
    """The session's input that just ended: the turns finished since the last
    ``input.ended`` (less any that went back to the queue), the comms calls
    those turns made, the wakes they took, the thread's replies, whether the
    person stopped it (a Stop after its first turn began). None when
    there is nothing to judge; with ``unheard`` (boot's pass), also when the
    session's process is working on an input now."""
    row = conn.execute("SELECT role, chat_id, thread_ts, retired_at IS NOT NULL, status FROM sessions WHERE id = ?",
                       (session_id,)).fetchone()
    if row is None or row[0] not in GATED_ROLES or (unheard and row[4] in WORKING):
        return None
    role, chat_id, thread_ts, retired, _status = row
    since = conn.execute("SELECT json_extract(data, '$.through') FROM events WHERE session_id = ? "
                         "AND type = 'input.ended' ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
    since = since[0] if since else 0
    through = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
    window = (session_id, since, through)
    turns = [{"id": t, "status": s, "error": e, "requeued": bool(json.loads(q or "[]")), "seq": n}
             for n, t, s, e, q in conn.execute(
                 "SELECT seq, turn_id, json_extract(data, '$.status'), json_extract(data, '$.error'), "
                 "json_extract(data, '$.wakes_requeued') FROM events WHERE session_id = ? AND type = 'turn.finished' "
                 "AND seq > ? AND seq <= ? ORDER BY seq", window)]
    # A turn whose wakes went back to the queue doesn't end its input: it runs again.
    redone = [i for i, t in enumerate(turns) if t["requeued"]]
    if redone:
        since, turns = turns[redone[-1]]["seq"], turns[redone[-1] + 1:]
    if not turns:
        return None
    ids = [t["id"] for t in turns]
    marks = ", ".join("?" * len(ids))
    ended = {t for (t,) in conn.execute(
        f"SELECT turn_id FROM events WHERE session_id = ? AND type = 'turn.stopped' AND turn_id IN ({marks}) "
        "AND json_extract(data, '$.by') = ?", (session_id, *ids, TURN_ENDED))}
    turns = [{**t, "status": "finished"} if t["id"] in ended else t for t in turns]
    # A Stop between the input's turns stops no turn: the session's own `stop` record says it.
    began = conn.execute("SELECT min(seq) FROM events WHERE session_id = ? AND type = 'turn.started' "
                         f"AND turn_id IN ({marks})", (session_id, *ids)).fetchone()[0]
    stopped = conn.execute("SELECT 1 FROM events WHERE session_id = ? AND type = 'session' AND "
                           "json_extract(data, '$.reason') = 'stop' AND seq > ? AND seq <= ? LIMIT 1",
                           (session_id, began or since, through)).fetchone() is not None
    # Only the calls these turns made: a decision model's calls for a
    # coordinator (no turn) answer nothing of the coordinator's (ch 11 §3.1).
    calls = [json.loads(d) for (d,) in conn.execute(
        f"SELECT data FROM events WHERE session_id = ? AND type = 'comms.call' AND turn_id IN ({marks}) ORDER BY seq",
        (session_id, *ids))]
    taken = conn.execute(f"SELECT id, reason FROM wakes WHERE turn_id IN ({marks})", ids).fetchall()
    # The forwards an input that only met the reply gate took: the gate's own input answers them.
    gated: list[str] = []
    nudged = False
    if any(r == GATE_REASON for _w, r in taken):
        before = conn.execute("SELECT json_extract(data, '$.turns'), json_extract(data, '$.answered') FROM events "
                              "WHERE session_id = ? AND type = 'input.ended' ORDER BY seq DESC LIMIT 1",
                              (session_id,)).fetchone()
        earlier = json.loads(before[0]) if before and before[0] else []
        nudged = role == "thread" and bool(before and before[1])    # the gate was the owner nudge
        if earlier:
            gated = [w.removeprefix("deleg:") for (w,) in conn.execute(
                f"SELECT id FROM wakes WHERE turn_id IN ({', '.join('?' * len(earlier))}) AND id LIKE 'deleg:%'",
                earlier)]
    replies = [text for (text,) in conn.execute(
        "SELECT text FROM messages WHERE author_session_id = ? AND author_kind = 'agent' AND thread_ts IS ? "
        "AND seq > ? AND seq <= ? ORDER BY seq", (session_id, thread_ts, since, through))] if role == "thread" else []
    # The owner's words this thread took and left unanswered, unless something will wake it again.
    owed = None
    if role == "thread" and not any(_answers_owner(c) for c in calls):
        owed = _owner_message(conn, [w for w, _r in taken], chat_id, thread_ts)
        if owed is not None and _still_working(conn, session_id, chat_id, thread_ts):
            owed = None
    return {"session_id": session_id, "role": role, "chat_id": chat_id, "thread_ts": thread_ts, "retired": retired,
            "since": since, "through": through, "turns": turns, "calls": calls, "reasons": {r for _w, r in taken},
            "replies": replies, "messages": [w.removeprefix("msg:") for w, _r in taken if w.startswith("msg:")],
            "hops": [w.removeprefix("deleg:") for w, _r in taken if w.startswith("deleg:")], "gated_hops": gated,
            "decided": [w.split(":")[1] for w, r in taken if r == "review-answered"],
            "errors": [t["error"] for t in turns if t["error"]], "answered": any(_answers(c) for c in calls),
            "unanswered": False, "stopped": stopped, "owed": owed, "nudged": nudged}


def _ended(w: Writes, found: Mapping[str, Any]) -> None:
    """``input.ended``: what was judged, so the next input starts after it;
    ``turn.unanswered`` too when the gate was ignored."""
    ids = [t["id"] for t in found["turns"]]
    columns = {"session_id": found["session_id"], "chat_id": found["chat_id"], "thread_ts": found["thread_ts"],
               "turn_id": ids[-1]}
    if found["unanswered"]:
        w.append("turn.unanswered", {"turns": ids}, **columns)
    w.append("input.ended", {"turns": ids, "through": found["through"], "answered": found["answered"]}, **columns)


def _decisions(w: Writes, found: Mapping[str, Any]) -> None:
    """A coordinator's routing of the person's messages it took (ch 11 §3.1)."""
    actions = [{"kind": kind, **{k: c[k] for k in ("thread_id", "hop_id", "review_id", "message_id") if c.get(k)}}
               for c in found["calls"] if c.get("ok") and (kind := router.action_of(c)) is not None]
    for message_id in found["messages"]:
        router.record(w, chat_id=found["chat_id"], message_id=message_id, decided_by="agent",
                      route={"provider": "agent", "actions": actions})


def _settle_asks(w: Writes, found: Mapping[str, Any]) -> None:
    """A project's asks the workspace coordinator took in an input it ended
    with ``no_reply_needed`` are answered: there is nothing more to say, and
    nothing else would ever close them (only ``forward_to_project`` answers
    an ask). One the input forwarded is answered already; one it carried to
    the founder (an ``ask``) or spoke about (``post_message``) stays open for
    the answer still to come."""
    if found["role"] != "workspace-coordinator" or not found["hops"]:
        return
    done = [c for c in found["calls"] if c.get("ok")]
    if not any(c.get("tool") == "no_reply_needed" for c in done) or any(
            c.get("tool") in ("post_message", "ask") for c in done):
        return
    marks = ", ".join("?" * len(found["hops"]))
    for (hop_id,) in w.execute(f"SELECT id FROM hops WHERE id IN ({marks}) AND kind = 'ask' "
                               "AND to_role = 'workspace-coordinator' AND state <> 'answered'",
                               found["hops"]).fetchall():
        rows.set_hop_state(w, hop_id, "answered")


#: The calls that give a forward's work to a thread.
THREAD_CALLS = ("create_task", "message_thread", "continue_thread")


def _requests(w: Writes, found: Mapping[str, Any], *, failed: bool) -> None:
    """What a project coordinator's input did with the workspace requests it
    took (``chats/requests.py``): the threads it briefed or messaged since
    the forward serve it, unless it linked them already; with none, a post
    and no thread call answered it directly, and a failed or stopped input
    failed it. Anything else leaves it open (it asked the workspace, say)."""
    if found["role"] != "project-coordinator":
        return
    taken = requests.taken(w, [*found["hops"], *found.get("gated_hops", ())])
    done = [c for c in found["calls"] if c.get("ok")]
    threaded = any(c.get("tool") in THREAD_CALLS for c in done)
    for request in taken:
        if requests.threads(w, request["id"]):
            continue
        sent = w.execute("SELECT seq FROM hops WHERE id = ?", (request["id"],)).fetchone()
        after = sent[0] if sent else 0
        briefed = [ts for (ts,) in w.execute(
            "SELECT DISTINCT thread_ts FROM hops WHERE from_session = ? AND to_role = 'thread' AND kind IN "
            "('brief', 'relay', 'answer') AND thread_ts IS NOT NULL AND seq > ? AND seq <= ? ORDER BY seq",
            (found["session_id"], after, found["through"]))]
        for ts in briefed:
            requests.link(w, request["id"], found["chat_id"], ts)
        if briefed:
            continue
        cause = found["turns"][-1]["id"]
        if failed:
            why = found["errors"][-1] if found["errors"] else "its turn was stopped or ended without an answer"
            requests.tell_workspace(w, request, what="failed", cause=cause, state="failed",
                                    note=f"The project's coordinator could not take it: {why}")
            continue
        if threaded or not any(c.get("tool") == "post_message" for c in done):
            continue
        posted = w.execute("SELECT text FROM messages WHERE author_session_id = ? AND chat_id = ? AND thread_ts IS "
                           "NULL AND seq > ? AND seq <= ? ORDER BY seq DESC LIMIT 1",
                           (found["session_id"], found["chat_id"], after, found["through"])).fetchone()
        if posted:
            requests.tell_workspace(w, request, what="answered", cause=cause, state="answered", note=posted[0])


def _answers(call: Mapping[str, Any]) -> bool:
    """A call that answers an input (ch 11 §5; ch 12 §3)."""
    if not call.get("ok"):
        return False
    return call.get("kind") == "terminal" or _hands_on(call) or call.get("tool") == "propose_project" or (
        call.get("tool") == "ask" and bool(call.get("blocking")))


def _hands_on(call: Mapping[str, Any]) -> bool:
    """A call that handed the work on: a routing tool, or an ``ask`` to the
    coordinator or the workspace. An ask to the founder hands nothing on;
    only a blocking one answers the input."""
    return bool(call.get("ok")) and (call.get("kind") == "routing" or (
        call.get("tool") == "ask" and call.get("to") in ("coordinator", "workspace")))


# A call the owner sees.
def _answers_owner(call: Mapping[str, Any]) -> bool:
    return bool(call.get("ok")) and (call.get("tool") in OWNER_ANSWERS or (
        call.get("tool") == "ask" and call.get("to") == "founder"))


# The newest owner message the input's wakes carried to the thread.
def _owner_message(conn, wake_ids: Sequence[str], chat_id: str, thread_ts: str | None) -> dict[str, Any] | None:
    ids: list[str] = []
    for wake_id in wake_ids:
        kind, _, ref = wake_id.partition(":")
        if kind == "msg":
            ids.append(ref)
        elif kind == "try":
            ids += [m for (m,) in conn.execute("SELECT id FROM messages WHERE chat_id = ? AND thread_ts IS ? AND "
                                               "author_kind = 'owner' ORDER BY seq LIMIT 1", (chat_id, thread_ts))]
        elif kind == "deleg":
            row = conn.execute("SELECT message_ids FROM hops WHERE id = ? AND kind IN ('brief', 'relay', 'answer')",
                               (ref,)).fetchone()
            ids += json.loads(row[0] or "[]") if row else []
    if not ids:
        return None
    row = conn.execute(f"SELECT id, text FROM messages WHERE id IN ({', '.join('?' * len(ids))}) AND "
                       "author_kind = 'owner' ORDER BY seq DESC LIMIT 1", ids).fetchone()
    return {"id": row[0], "text": row[1]} if row else None


# Something will wake the thread again, so its answer to the owner can wait for it.
def _still_working(conn, session_id: str, chat_id: str, thread_ts: str | None) -> bool:
    checks = (
        ("SELECT 1 FROM wakes WHERE session_id = ? AND state IN ('queued', 'taken') LIMIT 1", (session_id,)),
        ("SELECT 1 FROM runs WHERE session_id = ? AND background = 1 AND state IN ('running', 'waiting') LIMIT 1",
         (session_id,)),
        ("SELECT 1 FROM hops WHERE from_session = ? AND kind = 'ask' AND state <> 'answered' LIMIT 1", (session_id,)),
        ("SELECT 1 FROM review_items WHERE session_id = ? AND state = 'open' AND kind IN ('question', 'approval', "
         "'action') LIMIT 1", (session_id,)),
    )
    return bool(timers.addressed(conn, chat_id=chat_id, role="thread", thread_ts=thread_ts)) or any(
        conn.execute(sql, params).fetchone() for sql, params in checks)


# The owner's words on one short line.
def _quote(text: str) -> str:
    said = " ".join(text.split())
    return said if len(said) <= 80 else said[:79] + "…"


def wake_coordinator(w: Writes, *, chat_id: str, thread: Mapping[str, Any], session_id: str, wake_id: str,
                     reason: str, cause: str, note: str, cited: Sequence[Mapping[str, Any]] = (),
                     notes: Sequence[str] = ()) -> None:
    """A ``status`` hop from the thread and its ``later``, background wake to the chat's live coordinator, if any."""
    coordinator = live_coordinator(w, chat_id)
    if coordinator is None:
        return
    hop = rows.add_hop(w, chat_id=chat_id, thread_ts=thread["ts"], kind="status", from_role="thread",
                       from_session=session_id, to_role="project-coordinator", to_session=coordinator,
                       via=["thread"], cause=cause, message_ids=[m["id"] for m in cited], wake_id=wake_id)
    said = " ".join(n for n in (STATUS_FROM.format(title=thread["title"], ts=thread["ts"]), *notes) if n)
    w.wake(coordinator, Wake(id=wake_id, priority="later", reason=reason, background=True, text=envelope.relay(
        sender_role="thread", sender_session=session_id, cited=cited, reason=reason, note=note, now=w.now,
        hop=hop["id"], system_note=said)))


def _status(w: Writes, found: Mapping[str, Any], thread: Mapping[str, Any], card: Mapping[str, Any],
            turn_id: str) -> None:
    """A failed input's status hop and its ``later`` wake to the thread's
    coordinator (ch 11 §7.5, D37): what failed, and the owner's own messages
    in the thread that this input took, so the coordinator knows what the
    owner asked the thread directly (§7.2) and never takes it for the
    thread's own idea."""
    asked = [m for m in (rows.get_message(w, mid) for mid in found["messages"]) if m and m["author_kind"] == "owner"]
    notes = [_decided(w, item_id) for item_id in found["decided"]] + ([STATUS_NOTE] if asked else [])
    wake_coordinator(w, chat_id=found["chat_id"], thread=thread, session_id=found["session_id"],
                     wake_id=f"status:{thread['ts']}:{turn_id}", reason="delegation-status", cause=turn_id,
                     note=f"Thread “{thread['title']}” is {card['state']}: {card['happened']}", cited=asked,
                     notes=notes)
    requests.for_thread(w, chat_id=found["chat_id"], thread=thread, what="failed", cause=turn_id,
                        note=f"{card['state']}: {card['happened']}", states=("open",))


def _idle(w: Writes, found: Mapping[str, Any]) -> None:
    """Wake the coordinator once per input it started that left the thread stalled with its task open."""
    if not found["hops"]:
        return
    marks = ", ".join("?" * len(found["hops"]))
    started = w.execute(f"SELECT id FROM hops WHERE id IN ({marks}) AND to_role = 'thread' "
                        "AND kind IN ('brief', 'relay', 'answer') ORDER BY seq DESC LIMIT 1", found["hops"]).fetchone()
    thread = rows.get_thread(w, found["chat_id"], found["thread_ts"]) if started else None
    if thread is None or thread["activity"] != "stalled" or tasks.of_thread(
            w, found["chat_id"], found["thread_ts"]) is None:
        return
    last = found["replies"][-1] if found["replies"] else "none"
    wake_coordinator(w, chat_id=found["chat_id"], thread=thread, session_id=found["session_id"],
                     wake_id=f"idle:{started[0]}", reason="delegation-idle", cause=started[0],
                     note=f"Thread “{thread['title']}” went quiet with its task open. Its last reply: {last}")
    requests.for_thread(w, chat_id=found["chat_id"], thread=thread, what="idle", cause=started[0],
                        note=f"It went quiet with its task open. Its last reply: {last}", states=("open",))


def _decided(w: Writes, item_id: str) -> str:
    """What the owner decided on a review item the thread's input carried out."""
    row = w.execute("SELECT title, decision FROM review_items WHERE id = ?", (item_id,)).fetchone()
    if row is None or row[1] is None:
        return ""
    decision = json.loads(row[1])
    said = decision.get("answer") or decision.get("option") or decision.get("decision")
    return f"The owner decided review item {item_id} (“{row[0]}”): {said}. This input followed that decision."
