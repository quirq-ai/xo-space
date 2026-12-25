"""What the engine writes, as SQL run inside one store transaction each
(ch 08 §3). These functions run on the store's thread: plain SQL, no awaiting.

Event types follow the stream's vocabulary (ch 09 §3): ``session``,
``turn.started``, ``turn.finished``, ``turn.stopped``, ``pool``; the
``run.*`` events are ``storm/runs/records.py``'s. A root turn's durable
contract events are kept as ``step.*`` events (the history the presenter
rebuilds blocks from, ch 09 §2); a sub-agent's own steps are not stored
(ch 14 §2.1).
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.review import request_sha256
from services.cowork_agent.storm.store import hand_back, scrub

#: A root turn's durable events, as the state log keeps them.
STEP_TYPES: Mapping[type, str] = {
    c.ToolStarted: "step.tool", c.ToolFinished: "step.tool_done", c.TextDone: "step.text",
    c.ThinkingDone: "step.thinking", c.PlanUpdated: "step.plan", c.PermissionRequested: "step.permission",
    c.PermissionResolved: "step.permission_done", c.QuestionAsked: "step.question",
    c.QuestionAnswered: "step.question_done", c.Notice: "step.notice", c.Error: "step.error",
}
#: What counts as one of a turn's steps (the presenter's units, ch 09 §2).
COUNTED_STEPS = (c.ToolStarted, c.TextDone, c.ThinkingDone, c.PlanUpdated)
#: The envelope every contract event carries: it goes to the event's columns
#: or is dropped (``raw`` is never stored).
_ENVELOPE = frozenset({"session", "ts", "seq", "native_id", "turn_id", "run", "raw"})


class StaleEpoch(Exception):
    """A write from a process whose session has since moved to a new epoch
    (ch 07 §9.2): it is dropped, never applied."""

    def __init__(self, session_id: str, epoch: int, current: int | None) -> None:
        super().__init__(f"session {session_id}: a write from epoch {epoch} (the session is at {current})")
        self.session_id, self.epoch, self.current = session_id, epoch, current


@dataclass(frozen=True)
class Ids:
    """The ids a session's events carry in their columns."""

    session_id: str
    chat_id: str | None = None
    thread_ts: str | None = None

    def columns(self, **more: Any) -> dict[str, Any]:
        return {"session_id": self.session_id, "chat_id": self.chat_id, "thread_ts": self.thread_ts, **more}


def fence(w: Writes, session_id: str, epoch: int) -> None:
    """Compare-and-set on the epoch: every write for an attached process
    starts here."""
    row = w.execute("SELECT epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None or row[0] != epoch:
        raise StaleEpoch(session_id, epoch, row[0] if row else None)


def set_status(w: Writes, ids: Ids, status: str, epoch: int, data: Mapping[str, Any] | None = None) -> None:
    w.execute("UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?", (status, w.now, ids.session_id))
    w.append("session", {"status": status, **(data or {})}, **ids.columns(epoch=epoch))


def end_retired_waits(w: Writes, session_ids: Iterable[str] | None = None) -> list[str]:
    """Retired sessions (of ``session_ids``, else every one) still
    ``queued`` go cold, saying so: nothing admits a retired session, so its
    wait has ended (its queued work moved to its successor, or was
    dropped). Returns their ids."""
    rows = w.execute("SELECT id, chat_id, thread_ts, epoch FROM sessions WHERE status = 'queued' "
                     "AND retired_at IS NOT NULL ORDER BY id").fetchall()
    wanted = None if session_ids is None else set(session_ids)
    ended = []
    for session_id, chat_id, thread_ts, epoch in rows:
        if wanted is None or session_id in wanted:
            set_status(w, Ids(session_id, chat_id, thread_ts), "cold", epoch, {"reason": "retired_wait_ended"})
            ended.append(session_id)
    return ended


def native_never_submitted(conn: sqlite3.Connection, session_id: str, native_id: str) -> bool:
    """Positive durable proof, never inferred from absent turn acknowledgements.

    Session and native-input events survive retention. Old builds, imported
    history, and any submission attempt remain ambiguous and must never be
    silently replaced.
    """
    if conn.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,)).fetchone():
        return False
    row = conn.execute(
        "SELECT json_extract(data, '$.native_input') FROM events WHERE session_id = ? "
        "AND type IN ('session', 'native.input') "
        "AND json_extract(data, '$.native_id') = ? AND (json_extract(data, '$.native_input') IS NOT NULL "
        "OR json_extract(data, '$.reason') = 'attached') "
        "ORDER BY seq DESC LIMIT 1", (session_id, native_id)).fetchone()
    return row is not None and row[0] == "never_submitted"


class TurnIdTaken(Exception):
    """A runtime reused a turn id another session's turn has: the contract's
    turn ids must be unique, and one session's events never land on
    another's turn."""


def ensure_turn(w: Writes, ids: Ids, turn_id: str, origin: str, epoch: int, *,
                wakes: Sequence[str] | None = None) -> bool:
    """The turn's row and its ``turn.started``, once: the admission (after
    ``send``) and the runtime's ``TurnStarted`` may each come first. A turn
    an input started names its wakes (``wakes``), so a client ties the turn
    to its message when it starts; ``turn.finished`` names every wake the
    turn took."""
    inserted = w.execute(
        "INSERT INTO turns (id, session_id, epoch, origin, status, started_at) VALUES (?, ?, ?, ?, 'running', ?) "
        "ON CONFLICT (id) DO NOTHING", (turn_id, ids.session_id, epoch, origin, w.now)).rowcount == 1
    if inserted:
        w.append("turn.started", {"origin": origin, **({"wakes": list(wakes)} if wakes else {})},
                 **ids.columns(turn_id=turn_id, epoch=epoch))
    elif w.execute("SELECT session_id FROM turns WHERE id = ?", (turn_id,)).fetchone()[0] != ids.session_id:
        raise TurnIdTaken(f"turn id {turn_id} already belongs to another session")
    return inserted


def take_wakes(w: Writes, wake_ids: Iterable[str], turn_id: str, *, ended: "TurnEnd | None" = None,
               crash_note: str = "") -> tuple[str, list[str]]:
    """Hand the wakes to the turn: ``taken`` while it runs. If the turn
    already ended (its end was recorded before this take), the wakes get the
    fate its end gave its own: ``ended`` (the end just recorded) says
    whether they are consumed or handed back, and how that counts; without
    it, only a ``finished`` or ``stopped`` turn consumes them, and any other
    is taken for a crash (handed back with ``crash_note``, counted). A
    message is never consumed by a turn that crashed before it took it.
    Returns the state (``taken`` | ``consumed`` | ``handed_back``) and the
    wakes dropped at the redelivery bound."""
    status = w.execute("SELECT status FROM turns WHERE id = ?", (turn_id,)).fetchone()[0]
    wake_ids = list(wake_ids)
    if status == "running":
        note, counts, state = None, False, "taken"
    elif ended is not None:
        note, counts = ended.hand_back, ended.counts
        state = "consumed" if note is None else "handed_back"
    else:
        note = None if status in ("finished", "stopped") else crash_note
        counts, state = True, "consumed" if status in ("finished", "stopped") else "handed_back"
    done = w.now if state == "consumed" else None
    w.tx.conn.executemany(
        "UPDATE wakes SET state = ?, turn_id = ?, taken_at = ?, done_at = ? WHERE id = ? AND state = 'queued'",
        [("consumed" if state == "consumed" else "taken", turn_id, w.now, done, wake_id) for wake_id in wake_ids])
    if state == "consumed":
        scrub(w.tx, wake_ids)
    if state != "handed_back":
        return state, []
    _requeued, dropped = hand_back(w.tx, turn_id, note or crash_note, now=w.now, counts=counts)
    return state, dropped


@dataclass(frozen=True)
class TurnEnd:
    turn_id: str
    status: str                        # finished | failed | stopped | interrupted
    stop_reason: str | None
    error_class: str | None
    error: str | None
    usage: c.TokenUsage | None
    wall_ms: int
    wait_person_ms: int
    steps: int
    tool_calls: int
    peak_rss_kb: int | None
    rate_limit: Mapping[str, Any] | None
    stopped_by: str | None = None
    last_step: str | None = None
    hand_back: str | None = None       # the resume note when the wakes go back to the queue
    counts: bool = True                # a failure's hand-back counts toward the redelivery bound; a restart's doesn't


def finish_turn(w: Writes, ids: Ids, end: TurnEnd, epoch: int) -> list[str]:
    """The turn's numbers (ch 07 §11), what becomes of its wakes (consumed;
    or handed back with ``end.hand_back`` before them, dropped after too many
    tries), ``turn.finished`` (and ``turn.stopped`` after a Stop): one
    transaction. Returns the wakes dropped."""
    usage = dataclasses.asdict(end.usage) if end.usage else None
    cost = end.usage.cost_usd if end.usage else None
    w.execute("UPDATE turns SET status = ?, ended_at = ?, stop_reason = ?, error_class = ?, usage = json(?), "
              "cost_usd = ?, cost_source = ?, wall_ms = ?, wait_person_ms = ?, steps = ?, tool_calls = ?, "
              "peak_rss_kb = ?, rate_limit = json(?) WHERE id = ?",
              (end.status, w.now, end.stop_reason, end.error_class, _dumps(usage), cost,
               "reported" if cost is not None else None, end.wall_ms, end.wait_person_ms, end.steps,
               end.tool_calls, end.peak_rss_kb, _dumps(end.rate_limit), end.turn_id))
    wakes, requeued, dropped = [], [], []
    if end.hand_back is not None:
        requeued, dropped = hand_back(w.tx, end.turn_id, end.hand_back, now=w.now, counts=end.counts)
    else:
        wakes = [r[0] for r in w.execute("SELECT id FROM wakes WHERE turn_id = ? AND state = 'taken' ORDER BY rowid",
                                         (end.turn_id,)).fetchall()]
        w.execute("UPDATE wakes SET state = 'consumed', done_at = ? WHERE turn_id = ? AND state = 'taken'",
                  (w.now, end.turn_id))
        scrub(w.tx, wakes)
    w.append("turn.finished", {
        "status": end.status, "stop_reason": end.stop_reason, "error_class": end.error_class, "error": end.error,
        "wakes": wakes, "wakes_requeued": requeued, "wakes_dropped": dropped, "usage": usage, "cost_usd": cost, "wall_ms": end.wall_ms,
        "wait_person_ms": end.wait_person_ms, "steps": end.steps, "tool_calls": end.tool_calls,
        "peak_rss_kb": end.peak_rss_kb}, **ids.columns(turn_id=end.turn_id, epoch=epoch))
    if end.stopped_by is not None:
        w.append("turn.stopped", {"by": end.stopped_by, "last_step": end.last_step},
                 **ids.columns(turn_id=end.turn_id, epoch=epoch))
    return dropped


def step(w: Writes, ids: Ids, event: c.Event, epoch: int, *, began_seq: int | None = None) -> None:
    """``began_seq``: the latest stored event when it began to stream: its place among the thread's messages."""
    began = {} if began_seq is None else {"began_seq": began_seq}
    w.append(STEP_TYPES[type(event)], {**event_data(event), **began}, **ids.columns(turn_id=event.turn_id, epoch=epoch))


def event_data(event: c.Event) -> dict[str, Any]:
    """An event's own fields, without its envelope. A tool's or a request's
    raw input is left out: the CLI's transcript keeps it (ch 08 §4), and the
    neutral fields (title, target, command, paths) say what it was."""
    data = {k: v for k, v in dataclasses.asdict(event).items() if k not in _ENVELOPE}
    if isinstance(event, c.ToolStarted):
        data.pop("input", None)
    if isinstance(event, c.PermissionRequested):
        # The action's canonical hash, the one a grant binds to, so "the same
        # action" can be matched (the loop breaker, ch 15 §9) without the input.
        data["request"]["input_sha256"] = request_sha256(event.request)
        data["request"].pop("input", None)
    return data


def usage_totals(w: "Writes | sqlite3.Connection", session_id: str) -> dict[str, int]:
    """The session's tokens over every turn, as today's session-index row
    carries them."""
    row = w.execute(
        "SELECT coalesce(sum(json_extract(usage, '$.input')), 0), coalesce(sum(json_extract(usage, '$.output')), 0),"
        " coalesce(sum(json_extract(usage, '$.cache_write')), 0), coalesce(sum(json_extract(usage, '$.cache_read')), 0)"
        " FROM turns WHERE session_id = ?", (session_id,)).fetchone()
    return {"input_tokens": row[0], "output_tokens": row[1], "cache_creation_input_tokens": row[2],
            "cache_read_input_tokens": row[3]}


def _dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, default=str)
