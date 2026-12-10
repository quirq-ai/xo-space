"""The session engine: runs every storm session end to end (design ch 07).

It speaks only the runtime contract and never names an agent: per-runtime
differences reach it through each runtime's feature list.

Public API (what the surface packages call):

* ``create_session(spec, agent=, role=, preset=, …)`` → the session id;
* ``deliver(session_id, wake, …)`` queues an input (idempotent by the wake's
  id) and the engine admits it;
* ``stop(session_id, by=)`` stops the running turn and its sub-agents;
  ``stop_run(session_id, native_run_id, by=)`` stops one sub-agent;
* ``halt(session_id, reason=, by=)`` ends everything the session runs:
  interrupt, release, then every process carrying its marker;
* ``held(meta)`` / ``holding(chain)``: the founder's stop or pause over a
  session, from the engine's snapshot of the intents (``records.intents``),
  which a commit listener keeps, so admission never waits on the store;
  ``active(session_ids)``: those with a process a halt has to end;
* ``update(session_id, model=, effort=, permission_mode=)``;
* ``pause(session_id, reason=)`` / ``resume(session_id)``: the loop
  breaker's hold, no new turns;
* ``subscribe(listener)`` / ``unsubscribe(listener)`` for the stream
  (``ports.Listener``; ``boot(listeners=…)`` registers before admission);
  ``boot(preparers=…)`` for what a process needs on disk (``ports.Preparer``);
  ``boot(checks=…)`` for what looks at a session's folder before each turn
  (``ports.TurnCheck``); ``boot(notes=…)`` for what a new turn's input
  starts with (``ports.TurnNote``);
* ``deliver_decision(…)`` for the review queue;
* ``pool(agent, account)``: an account's pool as it stands now, computed
  from the space advisory's facts, the founder's ``paid`` intent and the
  clock (``admission.standing``); ``refresh_pools(…)`` recomputes pools
  and halts the live sessions of each the paid gate holds (the threshold
  watcher, which the advisory's changes drive); ``admits_background(agent)``
  for a model call outside any session;
* ``status()``, ``list_sessions(…)``, ``get_session(…)``, ``runtime(…)``,
  ``live_progress(…)`` for the routes.

One owner per change: a session's process events are recorded by its pump
(``session.LiveSession``); operations on a session (attach, send, stop,
update, release) hold its lock; everything else here runs on the event loop
and writes through the store, one transaction per change, the store's seq
being the order. No polling: admission runs when something changes (a wake, a
turn's end, a pool change, a timer). The daily retention prune
(``store.retention``, ch 08 §6) runs here too, so it starts and stops with
the engine and only ever prunes the store this engine holds the lock of.

Bounds on retry loops (not caps on work, §0.17): a session whose turn failed
on a retryable error or whose CLI died, or whose process could not start,
waits 1, 2, 4 … 60 s (jittered) before the next try, the delay growing until
a turn completes; a non-retryable failure to start waits for the person's
next message; a wake is handed back at most ``MAX_REDELIVERIES`` times.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import math
import mimetypes
import os
import random
import secrets
import stat
import statistics
import sys
import uuid
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence

from services import advisory as space_advisory
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import composio, redact
from services.cowork_agent.storm.control import marker, sweep
from services.cowork_agent.storm.control.halt import EVENT as HALT_EVENT
from services.cowork_agent.storm.control.halt import Halted
from services.cowork_agent.storm.engine import admission, records
from services.cowork_agent.storm.engine.admission import Candidate, Pool, Wait
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs
from services.cowork_agent.storm.engine.model import (
    IMAGE_INPUT_MAX_BYTES,
    PERSON_MESSAGE,
    PRIORITY_RANK,
    ROLES,
    STATUSES,
    AlreadyDecided,
    Ask,
    CallRef,
    Decision,
    Delivery,
    IntentRefused,
    SessionNotFound,
    SessionRefused,
    StopResult,
    Unsupported,
    Wake,
    WouldStopRuns,
    founder_hold,
)
from services.cowork_agent.storm.engine.places import project_of, write_index_row
from services.cowork_agent.storm.engine.ports import (
    Clock,
    Listener,
    LoopClock,
    NoReviewDesk,
    Preparer,
    ReviewDesk,
    RunsAggregate,
    RunsListener,
    Timer,
    TurnCheck,
    TurnNote,
    Writes,
    iso,
)
from services.cowork_agent.storm.engine.session import (
    GRANT_TTL_S,
    STOP_CLOSE,
    STOPS_RUNS,
    TURN_ENDED,
    LiveSession,
    Meta,
    Outcome,
    Turn,
    native,
    report_rows,
)
from services.cowork_agent.storm.engine.specs import spec_from_json, spec_to_json, token_digest, wants_session_token
from services.cowork_agent.storm.records import intents
from services.cowork_agent.storm.records.intents import Intent
from services.cowork_agent.storm.review.paths import declared_project_config_paths
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.runs.live import Progress
from services.cowork_agent.storm.store import (
    RESUME_NOTE,
    EngineLock,
    RecoveryReport,
    Store,
    StoredEvent,
    hand_back,
    last_step,
    scrub,
)
from services.cowork_agent.storm.store import retention
from services.cowork_agent.storm.store.recovery import own_work
from services.periodic import run_forever
from services.timestamps import parse_ts
from utils.commands import reap_orphan, spawn_stream

log = logging.getLogger(__name__)

IDLE_RELEASE_S = 10 * 60
#: Retry backoff: the first delay, the longest, and the jitter around each.
RETRY_FIRST_S = 1.0
RETRY_MAX_S = 60.0
RETRY_JITTER = 0.2
#: How many recent latencies ``status()`` summarises.
LATENCY_SAMPLES = 200
#: The ``session`` event's reason when a "send now" joins the turn instead
#: (it would stop background runs it wasn't confirmed for, §0.68).
NOW_BECAME_ADD = "now_became_add"
#: How often the engine tries to settle a session whose store write failed
#: (closed and held until then, so its taken wakes go back before any new turn).
STORE_RETRY_S = 10.0
STORE_FAILED = "because the store could not record it"
#: Open parked review items, per session: the session waits for the
#: decision (ch 07 §2, §6), except for a new message from the person.
_DECISION_HOLDS = ("SELECT session_id, group_concat(id, ' '), min(expires_at) FROM review_items "
                   "WHERE state = 'open' AND parked = 1 AND session_id IS NOT NULL "
                   "AND (expires_at IS NULL OR expires_at > ?) GROUP BY session_id")
#: A person's new message (not one handed back): they are here.
_NEW_PERSON_MESSAGE = ("id LIKE 'msg:%' AND json_extract(meta, '$.origin') = 'person' "
                       "AND coalesce(json_extract(meta, '$.handed_back'), 0) = 0")
#: How long shutdown waits for every session's process to close, then for the
#: engine's other tasks (index rows, reaping) to finish.
#: Storm's whole shutdown, held calls parked first. restart.sh sends SIGKILL
#: 10 s after SIGTERM, and server.py stops telemetry and its own tasks after
#: storm, so storm keeps well inside that; what a slow close leaves running,
#: the next boot's recovery stops.
SHUTDOWN_BUDGET_S = 6.0
#: A pool's account when the runtime reports none (logged out, or no way to tell).
DEFAULT_ACCOUNT = "default"
#: The hex digits of a new id (``cse_…``, ``grant_…``).
ID_HEX = 16
#: A comms token's random bytes (ch 12 §2.2).
TOKEN_BYTES = 32
#: A session's run aggregate goes on the stream at most this often (ch 14 §2.1).
RUNS_INTERVAL_S = 1.0
#: Consecutive failed starts (a process that dies before it takes its wake,
#: or a retryable failure to open) before the session waits for the person,
#: like a start that fails for good. A bound on a retry loop, not a cap.
MAX_FAILED_STARTS = 5
#: How long a failed start waits for the advisory's read of its runtime.
RUNTIME_READ_S = 10.0
#: The least time between two reads of an unavailable runtime that waiting work asks for.
RUNTIME_RECHECK_S = 5.0
#: How long a new turn waits for each of its notes (``ports.TurnNote``): a
#: read of a small log, so this only bounds a stuck disk.
NOTE_WAIT_S = 2.0
#: How long a halt's interrupt waits for the turn to end before the runtime
#: ends the process (a Stop waits ``session.STOP_GRACE_S``): the release
#: comes right after, so waiting longer only lets a turn that ignores the
#: interrupt run on.
HALT_GRACE_S = 1.0
#: Who halts a pool's sessions at the paid gate, and the halt's reason.
ENGINE = "engine"
PAID_HALT = "paid_threshold"
#: Why such a halt ended a turn, in its session's note.
PAID_HALTED = "because its account reached the founder's paid-usage hold"

RuntimeLoader = Callable[[str], "c.Runtime | None"]


def pool_id(agent: str, account: str | None) -> str:
    """A pool is one agent's account (ch 07 §5.1)."""
    return f"{agent}:{account or DEFAULT_ACCOUNT}"


def pool_agent(pool: str) -> str:
    """The agent a pool id belongs to (``pool_id``'s first part)."""
    return pool.split(":", 1)[0]


def pool_account(pool: str) -> str | None:
    """The account a pool id names (``pool_id``'s second part), as the
    runtime reported it: None for one that reported none."""
    account = pool.split(":", 1)[1] if ":" in pool else DEFAULT_ACCOUNT
    return None if account == DEFAULT_ACCOUNT else account


@dataclass
class _Backoff:
    not_before: float                    # monotonic; inf: until the person's next message
    delay: float
    why: str
    failed_starts: int = 0


class Engine:
    def __init__(self, store: Store, lock: EngineLock, *, runtimes: RuntimeLoader, providers: Sequence[str],
                 desk: ReviewDesk | None = None, clock: Clock | None = None,
                 xo_ports: frozenset[int] = frozenset(), listeners: Iterable[Listener] = (),
                 preparers: Iterable[Preparer] = (), checks: Iterable[TurnCheck] = (),
                 notes: Iterable[TurnNote] = (), spawner=spawn_stream,
                 advisory: space_advisory.Advisory | None = None) -> None:
        self.store = store
        self.lock = lock
        #: This Space in the process marker (``control.marker``): its store's path.
        self.space = marker.space_of(store.path)
        self.desk: ReviewDesk = desk or NoReviewDesk()
        self.clock: Clock = clock or LoopClock()
        #: The space advisory, told what turns see (usage, each turn's numbers, each session's
        #: process), naming each account its way (agent, account label); its calls do no I/O and
        #: never raise.
        self.advisory = advisory or space_advisory.current()
        self.xo_ports = xo_ports
        self.catalogs = Catalogs()              # each runtime's last good catalog, for effort labels
        self.project_config_paths: tuple[str, ...] = ()
        self.main_checkout_config_paths: tuple[str, ...] = ()
        self._runtimes = runtimes
        self._providers = tuple(providers)
        self._spawner = spawner
        self._listeners: list[Listener] = list(listeners)
        self._preparers: tuple[Preparer, ...] = tuple(preparers)
        self._checks: tuple[TurnCheck, ...] = tuple(checks)
        self._notes: tuple[TurnNote, ...] = tuple(notes)
        self._live: dict[str, LiveSession] = {}
        self._metas: dict[str, Meta] = {}
        #: Each pool as last computed (``_refresh_pool``), its row and ``pool``
        #: event written when its state, reset or reason changes; at start,
        #: as the store last had it.
        self._pools: dict[str, Pool] = {}
        #: One lock per pool around each recompute and the write it makes, so
        #: two never record the same change twice or out of order.
        self._pool_locks: dict[str, asyncio.Lock] = {}
        #: Each pool's windows as last known, by name, until their reset: the
        #: lower bound that stands once the advisory's fact has aged out.
        self._last: dict[str, dict[str, admission.Seen]] = {}
        self._overloaded: set[str] = set()                   # pools whose service was overloaded (warn)
        #: The founder's answers to paid questions, by subject (``paid:<pool>:<reset>``):
        #: ``open``, ``continue`` or ``wait``; loaded at start, then kept as they commit.
        self._answers: dict[str, str] = {}
        self._halting: set[str] = set()                      # sessions the paid gate is halting now
        self._unwatch: Callable[[], None] | None = None      # the advisory's change listener
        self._deciding: set[str] = set()                     # review items whose decision is being written
        self._paused: dict[str, str] = {}                    # session → why it takes no new turns
        self.held_pauses: set[str] = set()                   # pause reasons only resume(lifting=reason) lifts
        #: The founder's intents, as the store has them (``records.intents``):
        #: loaded at start, then kept by the commit listener from each
        #: ``intent`` event, so admission reads them without waiting on the store.
        self._intents: dict[intents.Key, Intent] = {}
        self._admitting: set[str] = set()
        self._starting = 0
        self._next_spawn = 0.0
        self._backoff: dict[str, _Backoff] = {}
        self._survivors: set[str] = set()
        self._queued: dict[str, Wait] = {}                   # cold session → what it waits for
        # Items whose call is gone but the review queue couldn't park: their
        # sessions are held as if parked (fail closed) until the item is
        # decided, withdrawn or expires, or the person writes.
        self._unparked: dict[str, set[str]] = {}
        self._store_failed: set[str] = set()                 # closed on a failed write; held until settled
        self._unavailable: dict[str, tuple[str, str]] = {}   # agent → (the runtime fact it lacks, why)
        self._rechecked: dict[str, float] = {}               # agent → when its runtime was last read for waiting work
        self._timers: dict[str, Timer] = {}
        self._wakeup = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._loops: list[asyncio.Task] = []
        self._wake_to_start: deque[float] = deque(maxlen=LATENCY_SAMPLES)
        self._first_token: deque[float] = deque(maxlen=LATENCY_SAMPLES)
        self._closing = False

    # ── life ─────────────────────────────────────────────────────────────

    async def start(self, report: RecoveryReport) -> None:
        """After boot recovery: load the pools as stored, the pauses and the
        founder's answers on paid usage, hear the space advisory's changes,
        park the calls the restart left held (through the review queue),
        hold back sessions whose process survived recovery (a second process
        would fight it), and admit what recovery requeued."""
        self.store.on_commit(self._committed)
        marker.forget_own(self.space)
        self.project_config_paths = tuple(sorted({*self._every_runtimes("project_config_paths"),
                                                  *declared_project_config_paths()}))
        self.main_checkout_config_paths = self._every_runtimes("main_checkout_config_paths")
        # What storm stores is redacted of the CLIs' credentials, and so are
        # the logs of storm and of its runtimes (ch 16 §3).
        redact.watch_env(self._every_runtimes("auth_env"))
        redact.redact_logs(runtime_package(rt) for rt in self._available_runtimes())
        await asyncio.to_thread(composio.redact_token)

        def load(conn) -> tuple[list, list, list, dict, dict]:
            return (conn.execute("SELECT id, state, resets_at FROM pools").fetchall(),
                    conn.execute("SELECT DISTINCT session_id FROM procs WHERE session_id IS NOT NULL").fetchall(),
                    conn.execute("SELECT id, paused FROM sessions WHERE paused IS NOT NULL").fetchall(),
                    intents.load(conn),
                    dict(conn.execute("SELECT subject, CASE state WHEN 'open' THEN 'open' ELSE "
                                      "json_extract(decision, '$.decision') END FROM review_items WHERE subject "
                                      "LIKE ? AND state IN ('open', 'decided')", (f"{admission.PAID_SUBJECT}%",))))
        pools, survivors, paused, self._intents, self._answers = await self.store.read(load)
        self._pools = {pid: Pool(pid, state, resets_at) for pid, state, resets_at in pools}
        self._unwatch = self.advisory.live_usage.on_change(self._usage_changed)
        self._paused = dict(paused)
        self._survivors = {r[0] for r in survivors}
        await self._move_stranded()
        await self._park_restarted(report.calls_parked)
        if report.sessions_fenced:
            self._spawn(self._reconcile_restarted(report.sessions_fenced), "storm-runs-restart")
        for session_id in sorted(self._survivors & set(report.sessions_to_rekick)):
            log.warning("storm: not re-admitting %s: a process recovery could not stop may still run for it",
                        session_id)
            await self._say_held_back(session_id)
        self._loops = [asyncio.create_task(self._admission_loop(), name="storm-admission"),
                       asyncio.create_task(run_forever("storm retention prune", self._prune,
                                                       interval_s=lambda: retention.PRUNE_INTERVAL_S,
                                                       startup_delay_s=retention.PRUNE_FIRST_S, logger=log),
                                           name="storm-retention")]
        if self._pools:
            self._spawn(self.refresh_pools(list(self._pools)), "storm-pools")
        self.kick()

    async def _move_stranded(self) -> None:
        """Wakes still queued for a retired session (answers that reached a
        replaced coordinator before every wake went through ``Writes.wake``)
        move to its live successor, each with a ``wake.moved`` event, and go
        with its next input. Every boot looks; after the first, nothing is
        left to move. Then a retired session still ``queued`` goes cold:
        nothing admits a retired session, so it waits for nothing (an older
        build retired some without ending their wait)."""
        def move(w: Writes) -> tuple[list[str], list[str]]:
            stranded = [r[0] for r in w.execute(
                "SELECT DISTINCT w.session_id FROM wakes w JOIN sessions s ON s.id = w.session_id "
                "WHERE w.state = 'queued' AND s.retired_at IS NOT NULL ORDER BY w.session_id").fetchall()]
            moved = [wake_id for old in stranded for wake_id in w.move_queued(old)]
            return moved, records.end_retired_waits(w)
        moved, cold = await self.write(move)
        if moved:
            log.info("storm: %d wake(s) queued for retired sessions moved to their successors: %s", len(moved), moved)
        if cold:
            log.info("storm: %d retired session(s) still queued went cold: %s", len(cold), cold)

    def _available_runtimes(self) -> list[c.Runtime]:
        return [rt for name in self._providers if (rt := self._runtimes(name)) is not None]

    def _every_runtimes(self, feature: str) -> tuple[str, ...]:
        """The union of a values-only feature over every runtime this
        server has: a thread's checkout is watched for every CLI's config,
        and every CLI's credentials are redacted, whichever CLI runs it
        (ch 16 §2.1, §3)."""
        return tuple(sorted({p for rt in self._available_runtimes()
                             for p in rt.features().features.get(feature, c.FeatureSupport()).values}))

    def background_loops(self) -> list[asyncio.Task]:
        return list(self._loops)

    async def shutdown(self) -> None:
        """Stop admitting, release every process (a turn it ends is handed
        back, a held call is parked), and let go of the store and the lock."""
        self._closing = True
        if self._unwatch is not None:
            self._unwatch()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHUTDOWN_BUDGET_S

        def left() -> float:
            return max(0.0, deadline - loop.time())

        async def within(step: str, work: Awaitable[Any]) -> None:
            try:
                await asyncio.wait_for(work, left())
            except asyncio.TimeoutError:
                log.error("storm: shutdown's %s ran past its %s s budget; the next boot's recovery settles what "
                          "is left", step, SHUTDOWN_BUDGET_S)
        for task in self._loops:
            task.cancel()
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        admissions = [t for t in self._tasks if t.get_name().startswith("storm-admit")]
        for task in admissions:
            task.cancel()
        await within("admission", asyncio.gather(*self._loops, *admissions, return_exceptions=True))
        lives = list(self._live.values())
        # Held calls first: parked, their decision comes back as a grant and a wake however the close goes.
        await within("parking", asyncio.gather(*(live.park_held() for live in lives), return_exceptions=True))
        await within("closing", asyncio.gather(*(live.close("shutdown") for live in lives), return_exceptions=True))
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=left())
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.store.close()
        self.lock.release()

    # ── the public API ───────────────────────────────────────────────────

    def subscribe(self, listener: Listener) -> None:
        self._listeners.append(listener)

    async def features(self, session_id: str) -> c.FeatureList:
        """The feature list of the runtime the session runs on."""
        return (await self.session_runtime(session_id)).features()

    async def session_runtime(self, session_id: str) -> c.Runtime:
        """The runtime the session runs on (``SessionRefused`` no_runtime when
        this server has none for its agent)."""
        return self._runtime_or_refuse((await self.meta(session_id)).agent)

    def live_progress(self, session_id: str) -> dict[str, Progress]:
        """What each of the session's working sub-agents last reported, by
        its native id (empty when no process runs it)."""
        live = self._live.get(session_id)
        return dict(live.live_runs.progress) if live is not None else {}

    def runtime(self, agent: str) -> c.Runtime | None:
        """``agent``'s storm runtime in this server, or None when it has none."""
        return self._runtimes(agent)

    def held(self, meta: Meta) -> Intent | None:
        """The founder's stop or pause holding over the session now."""
        return self.holding(intents.scope_chain(meta))

    def holding(self, chain: Sequence[intents.Scope]) -> Intent | None:
        """The founder's stop or pause holding over the scopes ``chain`` now,
        from the engine's snapshot (no store read)."""
        return intents.run_state(chain, self._intents, self.clock.time())

    def turn_over(self, session_id: str, epoch: int) -> bool:
        """Did the agent end its running turn itself (``no_reply_needed``)?
        Then comms refuses that process's calls until its next turn."""
        live = self._live.get(session_id)
        return live is not None and live.epoch == epoch and live.turn_over

    def active(self, session_ids: Iterable[str]) -> list[str]:
        """Of these sessions, those with a process, or one being started or
        sent to now: what a halt has to end."""
        return [s for s in session_ids if s in self._live or s in self._admitting]

    def running(self, agent: str) -> list[str]:
        """The sessions with a process of ``agent`` now: what uninstalling it would stop."""
        return [sid for sid, live in self._live.items() if live.meta.agent == agent]

    async def admits_background(self, agent: str) -> bool:
        """May work nobody waits for (a model call outside any session, such
        as a thread's summary) call ``agent``'s model now? Only while the
        pool of the account it would run on admits ``later`` work: never
        while it is closed, held by the paid gate or near its limit. Such
        work starts outside admission, so this is its pool's gate; its
        caller checks the founder's stop or pause on its scope
        (``holding``)."""
        pool = await self._refresh_pool(await self._current_pool(agent))
        return pool.admits(PRIORITY_RANK["later"])

    def pool(self, agent: str, account: str | None) -> Pool:
        """The pool of ``agent``'s ``account`` as it stands now."""
        return self._compute(pool_id(agent, account))

    def _credits(self, pid: str) -> float | None:
        """The account's credit balance as the advisory knows it now, for the
        person's paid question (None: not reported, or stale)."""
        facts = self.advisory.live_usage.account(pool_agent(pid), pool_account(pid))
        return facts.paid.credits.at(self.advisory.now()).value if facts is not None else None

    def paid_pools(self) -> list[dict[str, Any]]:
        """Each pool this engine knows, as the founder's paid setting leaves
        it now: its effective mode and where that comes from (the pool's own,
        the Space's, or the default), its state, why and until when."""
        now_s = self.advisory.now()
        out = []
        for pid in sorted({*self._pools, *(live.pool for live in self._live.values())}):
            pool = self._compute(pid)
            own = self._intents.get(("pool", pid, "paid"))
            space = self._intents.get((*intents.SPACE, "paid"))
            if own is not None and own.live(now_s):
                mode, source = own.value, "pool"
            elif space is not None and space.live(now_s):
                mode, source = space.value, "space"
            else:
                mode, source = intents.PAID_DEFAULT, "default"
            out.append({"pool": pid, "agent": pool_agent(pid), "mode": mode, "source": source, "state": pool.state,
                        "reason": pool.reason, "resets_at": pool.resets_at, "asking": pool.question})
        return out

    async def health(self, agent: str):
        """``agent``'s health (``storm.health``): its runtime, login and
        usage limits now."""
        from services.cowork_agent.storm import health
        return await health.check(agent, self._runtimes(agent), self.pool)

    async def held_items(self, session_id: str) -> list[str]:
        """The open review items the session's process holds a call for."""
        await self.meta(session_id)
        live = self._live.get(session_id)
        return live.held_items() if live is not None else []

    def unsubscribe(self, listener: Listener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    async def create_session(self, spec: c.SessionSpec, *, agent: str, role: str, preset: str,
                             chat_id: str | None = None, thread_ts: str | None = None,
                             requires: Iterable[str] = (),
                             also: Callable[[Writes, str], None] | None = None) -> str:
        """A new cold session on ``agent`` for life (ch 10 §3.1). ``spec``
        comes ready from the caller's preset; ``requires`` lists features that
        must be enforced by the CLI or the host (ch 10 §9; ch 01 §6). ``also``
        runs in the same transaction, given the new id. ``IntentRefused``
        where the founder stopped or paused the chat (or the Space)."""
        if role not in ROLES:
            raise SessionRefused("bad_role", f"A session's role is one of {', '.join(sorted(ROLES))}, not {role!r}.")
        runtime = self._runtimes(agent)
        if runtime is None:
            raise SessionRefused("no_runtime", f"{agent} has no storm runtime, so storm can't run its sessions.")
        requires = tuple(requires)
        try:
            report = _admit(runtime, spec, requires, agent)
        except c.SpecRefused as exc:
            raise SessionRefused("spec_refused", exc.message) from exc
        session_id = f"cse_{uuid.uuid4().hex[:ID_HEX]}"
        spec_json, report_json = spec_to_json(spec), json.dumps(report_rows(report))
        pool = await self._current_pool(agent)
        now_s = self.clock.time()

        def create(w: Writes) -> None:
            # The one seam every creator goes through (threads, job runs, a
            # Move, coordinators, plain chats): nothing new
            # starts where the founder stopped or paused (w2-w3 design §3.5).
            chain = intents.chain(session_id, role=role, chat_id=chat_id, thread_ts=thread_ts)
            if (hold := intents.run_state(chain, intents.load(w.tx.conn), now_s)) is not None:
                raise IntentRefused(hold)
            seq = w.append("session", {"status": "cold", "reason": "created", "agent": agent, "role": role,
                                       "preset": preset}, session_id=session_id, chat_id=chat_id,
                           thread_ts=thread_ts, epoch=0)
            w.execute("INSERT INTO sessions (id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, report, "
                      "requires, status, epoch, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, json(?), "
                      "json(?), json(?), 'cold', 0, ?, ?)",
                      (session_id, seq, chat_id, thread_ts, role, preset, agent, pool, spec_json, report_json,
                       json.dumps(requires), w.now, w.now))
            if also is not None:
                also(w, session_id)
        await self.write(create)
        return session_id

    async def deliver(self, session_id: str, wake: Wake | Callable[[Writes], Wake], *,
                      confirm_stop_runs: int | None = None, also: Callable[[Writes], None] | None = None,
                      then: Callable[[Writes], None] | None = None) -> bool:
        """Queue ``wake`` in one transaction with ``also``/``then``; False if delivered, IntentRefused if stopped."""
        meta = await self.meta(session_id)
        if isinstance(wake, Wake) and wake.delivery == "now":
            self.refuses_now(session_id, confirm_stop_runs)
            wake = replace(wake, confirmed_runs=confirm_stop_runs)     # the interrupt checks it again (§0.68)

        def queue(w: Writes) -> bool:
            if w.execute("SELECT retired_at IS NOT NULL FROM sessions WHERE id = ?", (meta.id,)).fetchone()[0]:
                raise SessionRefused("session_retired", f"Session {meta.id} was retired; deliver to its successor.",
                                     status=409)
            if also is not None:
                also(w)
            built = wake if isinstance(wake, Wake) else wake(w)
            inserted = w.wake(meta.id, built)
            if w.refused is not None:       # said to the caller, never dropped silently
                raise IntentRefused(w.refused)
            if inserted and built.origin == "person" and built.id.startswith("msg:"):
                self._person_replied(w, meta.id, built.delivery)
            if then is not None:
                then(w)
            return inserted
        inserted = await self.write(queue)
        if inserted:
            self._clear_hold(session_id)    # a new message retries a session that waited for one
            if session_id in self._survivors:
                self._spawn(self._recheck_survivor(session_id), f"storm-survivor:{session_id}")
        return inserted

    def refuses_now(self, session_id: str, confirm_stop_runs: int | None) -> None:
        """``WouldStopRuns`` when a "send now" would stop the session's live
        background runs (its runtime's interrupt stops them) and the request
        hasn't confirmed their count; ``deliver`` checks it for a ``now``
        wake, and a caller may ask first, before it changes anything."""
        live = self._live.get(session_id)
        if live is None or live.facts.turn is None:
            return
        count = _runs_an_interrupt_stops(live)
        if count and confirm_stop_runs != count:
            raise WouldStopRuns(count)

    async def stop(self, session_id: str, *, by: str) -> StopResult:
        """Stop the running turn and the live sub-agents: each sub-agent
        where the runtime stops them, then the turn; after the grace the
        process group (ch 07 §7). With only sub-agents running, they are
        stopped. Records ``turn.stopped {by, last_step}`` for a turn; the
        session stays resumable. The 3-second Undo is the UI's (sedc 09 #1)."""
        await self.meta(session_id)
        live = self._live.get(session_id)
        if live is None:
            return StopResult(False)
        async with live.lock:
            turn_id, acted = await live.stop(by=by)
        return StopResult(acted, turn_id)

    async def halt(self, session_id: str, *, reason: str, by: str) -> Halted:
        """End everything the session runs, now (plan W3), in three phases:
        the running turn and its live sub-agents are interrupted (as by
        ``stop``, with ``HALT_GRACE_S``); the process is released, idle or
        not, so no CLI is left that could start a turn by itself; then every
        process still carrying the session's marker is stopped, whatever
        epoch started it (``control.sweep``). One ``session.halted`` event
        records why, who asked (``by``), what was killed and how long each
        phase took. A cold session gets the sweep alone.

        The mechanism only: it decides nothing and holds nothing back. A
        caller that wants the session to stay ended records that first (the
        founder's intent, ``control.founder``), so admission starts nothing
        for it after.
        A turn the release ends is stopped by ``by``: its wakes are consumed,
        as a Stop's are, never handed back. A stop that can't be recorded
        still releases and sweeps; a halt that can't be recorded is logged
        and still returns what it did."""
        meta = await self.meta(session_id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        turn_id, interrupted, released = None, False, False
        interrupt_s = release_s = 0.0
        live = self._live.get(session_id)
        if live is not None:
            async with live.lock:
                try:
                    turn_id, interrupted = await live.stop(by=by, grace_s=HALT_GRACE_S)
                except Exception:  # noqa: BLE001 - the release below ends the turn all the same
                    log.exception("storm: halting %s: its stop failed; releasing its process", session_id)
                stopped_at = loop.time()
                interrupt_s = stopped_at - started
                released = live.session is not None and not live.ended
                try:
                    await live.close(STOP_CLOSE)
                except Exception:  # noqa: BLE001 - the sweep below still stops what it ran
                    log.exception("storm: halting %s: closing its process failed; sweeping its marker", session_id)
                release_s = loop.time() - stopped_at
        swept = await sweep.sweep(self.space, session_id)
        halted = Halted(session_id=session_id, reason=reason, by=by, turn_id=turn_id, interrupted=interrupted,
                        released=released, swept=swept, interrupt_s=interrupt_s, release_s=release_s,
                        total_s=loop.time() - started)

        def record(w: Writes) -> None:
            status, epoch = w.execute("SELECT status, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()
            w.append(HALT_EVENT, halted.record(status), **meta.ids.columns(epoch=epoch))
        try:
            await self.write(record)
        except Exception:  # noqa: BLE001 - what it did can't be undone: said in the log instead
            log.exception("storm: session %s was halted (%s, by %s; %s) but the store couldn't record it",
                          session_id, reason, by, swept.record())
        if swept.survived:
            log.error("storm: halting %s left %d marked process(es) running: %s", session_id, len(swept.survived),
                      [proc.row() for proc in swept.survived])
        return halted

    @contextlib.asynccontextmanager
    async def between_inputs(self, session_id: str) -> AsyncIterator[bool]:
        """Hold the session's operations (no input is sent to it, no Stop or
        update runs) and say whether it is between inputs: no process, an
        idle one (the runtime said its CLI is done with its input, so never
        between an input's turns), or one whose end is recorded. What retires
        a session runs inside (ch 11 §6.2: never mid-turn); one starting is
        ``starting`` in the store, and a start that finds it retired doesn't
        happen."""
        live = self._live.get(session_id)
        if live is None:
            yield True
            return
        async with live.lock:
            yield live.idle or live.status() == "cold"

    def retired(self, session_id: str) -> None:
        """The session was retired (its successor carries its conversation,
        ch 11 §6.2): its process is released at once if idle, else when its
        turn ends. Nothing new is admitted for it."""
        live = self._live.get(session_id)
        if live is not None:
            live.recycle = True
            if live.idle:
                self.became_idle(live)

    async def stop_run(self, session_id: str, native_run_id: str, *, by: str) -> bool:
        """Stop one sub-agent (ch 14 §4.3), at once: the 3-second Undo is the
        UI's (sedc 09 #1). Its ``stop_requested_at`` is recorded; only the
        run's own end event confirms the stop. ``Unsupported`` (501,
        ``runs.stop``) where the runtime can't stop one. False when the run
        isn't working in a live process."""
        meta = await self.meta(session_id)
        if not native(self._runtime_or_refuse(meta.agent).features().features, "runs.stop"):
            raise Unsupported("runs.stop", f"{meta.agent} can't stop one sub-agent; stop the session to stop them all.")
        live = self._live.get(session_id)
        if live is None:
            return False
        async with live.lock:
            return await live.stop_run(native_run_id, by=by)

    async def stop_runs(self, session_id: str, native_run_ids: Sequence[str], *, by: str) -> list[str]:
        """Stop several sub-agents of a session together, its root agent
        running on (ch 14 §4.3, "stop all"); as ``stop_run`` for each, in
        one hold of the session. ``Unsupported`` (501, ``runs.stop``) where
        the runtime can't stop one, whether or not any is working. Returns
        the native ids a stop was sent to."""
        meta = await self.meta(session_id)
        if not native(self._runtime_or_refuse(meta.agent).features().features, "runs.stop"):
            raise Unsupported("runs.stop", f"{meta.agent} can't stop one sub-agent; stop the session to stop them all.")
        live = self._live.get(session_id)
        if live is None or not native_run_ids:
            return []
        async with live.lock:
            return await live.stop_runs(native_run_ids, by=by)

    async def pause(self, session_id: str, *, reason: str, also: Callable[[Writes], None] | None = None) -> None:
        """No new turns for the session until ``resume`` (the loop breaker,
        ch 15 §9). A running turn goes on; ``stop`` it to end it. Its wakes
        stay queued."""
        await self._set_paused(session_id, reason, also)

    async def resume(self, session_id: str, *, also: Callable[[Writes], None] | None = None,
                     lifting: str | None = None) -> bool:
        """Lift the session's pause; False, doing nothing, while it's a held pause and ``lifting`` doesn't name it."""
        held = self._paused.get(session_id)
        if held in self.held_pauses and lifting != held:
            return False
        await self._set_paused(session_id, None, also)
        self.kick()
        return True

    async def update(self, session_id: str, *, model: str | None = None, effort: c.Effort | None = None,
                     permission_mode: c.PermissionMode | None = None) -> dict[str, Any]:
        """Change the session's model, effort or permission mode where its
        runtime's feature list allows (ch 17 §2.1). A change applies from the
        next turn; effort, which restarts the process on some runtimes, waits
        until no sub-agent is running. The changed spec must pass what a new
        one does (the runtime's ``check()`` and the preset's ``requires``,
        ch 01 §6), live or cold, or nothing changes (``spec_refused``). What
        the runtime refused is reported (``update_refused``); what it took is
        kept. A picked model is kept as picked (an alias as its model); the
        CLI's own-choice row means no model override, and a model that takes
        no effort drops the session's effort. A new model that doesn't list
        the session's kept effort runs at its ``default_effort`` (else none),
        and the result's ``effort_reset`` says so (``applied`` False when the
        live process refused it; the thread paths post it on the thread);
        an effort sent with it must be one it lists. A live process can't
        clear an override, so it is released between turns and the next turn
        starts (resumed) without it. A change of permission mode also
        releases the process between turns."""
        meta = await self.meta(session_id)
        runtime = self._runtime_or_refuse(meta.agent)
        features = runtime.features().features
        for key, value in (("update.model", model), ("update.effort", effort)):
            if value is not None and not native(features, key):
                raise Unsupported(key, f"{meta.agent} can't change {key.split('.')[1].replace('_', ' ')} "
                                       "on a session.")
        row = await self.store.read(lambda conn: conn.execute("SELECT spec, requires FROM sessions WHERE id = ?",
                                                              (session_id,)).fetchone())
        spec = spec_from_json(row[0])
        catalog = await self._validate(runtime, features, spec, model, effort, permission_mode)
        changes = {k: v for k, v in (("model", model), ("effort", effort), ("permission_mode", permission_mode))
                   if v is not None}
        reset: dict[str, Any] | None = None
        if catalog is not None and model is not None:
            _owner, effort = catalog.resolve(model, effort)         # an alias sends the effort it implies
            carried = effort or spec.effort
            if effort is None and (reset := catalog.reset(model, carried)) is not None:
                carried = reset["to"]                               # the kept effort isn't the new model's: its default
            # The CLI's own-choice row clears the model override; a model that takes no effort clears the effort.
            changes["model"], kept, _takes = catalog.running(model, carried)
            if kept != spec.effort:
                changes["effort"] = kept
        if not changes:
            return await self.get_session(session_id)
        try:
            _admit(runtime, _changed(spec, changes), json.loads(row[1]), meta.agent)
        except c.SpecRefused as exc:
            raise SessionRefused("spec_refused", f"Nothing was changed: {exc.message}") from exc
        self._clear_hold(session_id)
        live = self._live.get(session_id)
        refused: list[c.SupportItem] = []
        async with (live.lock if live else contextlib.nullcontext()):
            if live is not None and live.session is not None and not live.ended:
                now = {"model": changes["model"]} if changes.get("model") is not None else {}
                if changes.get("effort") is not None:
                    if live.idle:
                        now["effort"] = changes["effort"]
                    else:
                        live.pending_effort = changes["effort"]
                if any(changes.get(k, "") is None and getattr(spec, k) is not None for k in ("model", "effort")):
                    # The contract has no live "clear the override": the process is released between
                    # turns, and the next one starts (resumed) on the new spec.
                    live.pending_effort = None
                    live.respawn = True
                if permission_mode is not None and permission_mode != live.spec.permissions.mode:
                    live.respawn = True
                if now:
                    try:
                        report = await live.update(**now)
                        refused = [i for i in report.items if i.support == "refused"]
                    except c.RuntimeFailure as exc:     # the process just ended: the spec applies at its next start
                        log.info("storm: session %s ended during an update (%s); it applies next time",
                                 session_id, exc.message)
            # A reset effort the live process refused is kept all the same: the process is released between
            # turns, so the next turn starts on a spec whose model and effort agree.
            reset_refused = reset is not None and any(i.feature == "update.effort" for i in refused)
            applied = {k: v for k, v in changes.items()
                       if f"update.{k}" not in {i.feature for i in refused} or (k == "effort" and reset_refused)}
            if reset_refused and live is not None:
                live.pending_effort = None
                live.respawn = True
            if reset is not None:
                reset["applied"] = "effort" in applied
                # The reset's effort wasn't asked for: its refusal is the reset's, not an update_refused.
                refused = [i for i in refused if i.feature != "update.effort"]
            if applied:
                new = _changed(spec, applied)
                if live is not None:
                    live.spec = new

                def save(w: Writes) -> None:
                    status, epoch = w.execute("SELECT status, epoch FROM sessions WHERE id = ?",
                                              (session_id,)).fetchone()
                    w.execute("UPDATE sessions SET spec = json(?), updated_at = ? WHERE id = ?",
                              (spec_to_json(new), w.now, session_id))
                    w.append("session", {"status": status, "reason": "updated", **applied},
                             **meta.ids.columns(epoch=epoch))
                await self.write(save)
        if live is not None and live.respawn:
            self.became_idle(live)                  # idle now: released at once; else at the turn's end
        if refused:
            raise SessionRefused("update_refused", "; ".join(f"{i.feature}: {i.note}" for i in refused))
        view = await self.get_session(session_id)
        return {**view, "effort_reset": reset} if reset is not None else view

    async def deliver_decision(self, item_id: str, decision: Decision, call: CallRef,
                               record: Callable[[Writes, Delivery], int]) -> Delivery:
        """The person decided the item asked for ``call``. ``record`` writes
        the decision (and its ``review.decided``) in the engine's transaction,
        compare-and-set on the item still being open (else it raises
        ``AlreadyDecided``), and returns that event's seq. The decision
        commits first; only then is anything delivered:

        * the call is still held by the process that asked: the answer goes
          into it (``in_call``);
        * otherwise (parked, its process gone, a later epoch running the
          session): an allowed permission becomes a single-use grant plus a
          ``now`` wake, anything else a ``now`` wake carrying the answer
          (ch 07 §6, §9.2).

        A failed write delivers nothing and leaves a held call held; a second
        decision while one is being written is refused (``AlreadyDecided``)."""
        if item_id in self._deciding:
            raise AlreadyDecided(item_id)
        self._deciding.add(item_id)
        try:
            return await self._deliver_decision(item_id, decision, call, record)
        finally:
            self._deciding.discard(item_id)

    async def _deliver_decision(self, item_id: str, decision: Decision, call: CallRef,
                                record: Callable[[Writes, Delivery], int]) -> Delivery:
        live = self._live.get(call.session_id)
        held = live.held_by_item(item_id) if live is not None and live.epoch == call.epoch and not live.stale \
            else None
        if held is not None and not held.future.done():
            await live.answer(held, decision, record)
            return "in_call"
        grant = call.kind == "permission" and decision.allow
        delivery: Delivery = "grant" if grant else "wake"
        expires = iso(self.clock.time() + GRANT_TTL_S)

        def deliver(w: Writes) -> None:
            seq = record(w, delivery)
            if grant:
                w.execute("INSERT INTO grants (id, session_id, tool, input_sha256, created_at, expires_at) "
                          "VALUES (?, ?, ?, ?, ?, ?)", (f"grant_{uuid.uuid4().hex[:ID_HEX]}", call.session_id,
                                                        call.tool, call.input_sha256, w.now, expires))
            # As typed for the asking session; plain text, so the scrub that
            # consumes it redacts it as it stands (§0.112).
            w.wake(call.session_id, Wake(id=f"review:{item_id}:{seq}", text=_decision_text(call, decision),
                                         priority="now", reason="review", origin="system"))
        if held is not None:            # its call died with the process: settled here, never parked again
            await live.settle(held, deliver)
        else:
            await self.write(deliver)
        return delivery

    # ── reads ────────────────────────────────────────────────────────────

    async def meta(self, session_id: str) -> Meta:
        metas = await self._load_metas([session_id])
        if session_id not in metas:
            raise SessionNotFound(session_id)
        return metas[session_id]

    async def _load_metas(self, session_ids: Sequence[str]) -> dict[str, Meta]:
        """What never changes for each session, read once per server life
        (one query for all that aren't known yet)."""
        missing = [s for s in session_ids if s not in self._metas]
        if missing:
            marks = ", ".join("?" * len(missing))
            rows = await self.store.read(lambda conn: conn.execute(
                "SELECT s.id, s.agent, s.role, s.preset, s.chat_id, s.thread_ts, ch.project_pid, "
                "json_extract(s.spec, '$.cwd') FROM sessions s LEFT JOIN chats ch ON ch.id = s.chat_id "
                f"WHERE s.id IN ({marks})", missing).fetchall())
            projects = await asyncio.to_thread(lambda: [project_of(r[7]).name for r in rows])
            for (*fields, _cwd), project in zip(rows, projects):
                self._metas[fields[0]] = Meta(*fields, project=fields[4] or project)
        return {s: self._metas[s] for s in session_ids if s in self._metas}

    def _read_holds(self) -> Callable[[Any], dict[str, tuple[list[str], str | None]]]:
        """A store read: each session's open items its process no longer
        holds a call for (parked, or whose park failed), with the earliest
        expiry. Unparked items that were decided, withdrawn or expired are
        let go."""
        now = iso(self.clock.time())
        unparked = {s: set(items) for s, items in self._unparked.items()}

        def read(conn) -> dict[str, tuple[list[str], str | None]]:
            holds = {s: (items.split(), expires) for s, items, expires in conn.execute(_DECISION_HOLDS, (now,))}
            for session_id, items in unparked.items():
                marks = ", ".join("?" * len(items))
                for item, expires in conn.execute(
                        f"SELECT id, expires_at FROM review_items WHERE id IN ({marks}) AND state = 'open' "
                        "AND (expires_at IS NULL OR expires_at > ?)", (*items, now)):
                    have, soonest = holds.get(session_id, ([], None))
                    holds[session_id] = (sorted({*have, item}), min(filter(None, (soonest, expires)), default=None))
            return holds
        return read

    def _forget_unparked(self, holds: Mapping[str, tuple[list[str], str | None]]) -> None:
        for session_id in list(self._unparked):
            self._unparked[session_id] &= set(holds.get(session_id, ([], None))[0])
            if not self._unparked[session_id]:
                del self._unparked[session_id]

    async def _holds(self, session_ids: Iterable[str]) -> dict[str, list[str]]:
        """The items each of these sessions waits on a decision for."""
        ids = set(session_ids)
        holds = await self.store.read(self._read_holds())
        return {s: items for s, (items, _expires) in holds.items() if s in ids}

    def park_item(self, w: Writes, session_id: str, item_id: str, reason: str) -> None:
        """Park an item whose call is gone (inside a transaction). If the
        review queue fails, only its part is undone and the session is held
        as if the item were parked (fail closed): no open item whose call is
        gone is ever left without a hold."""
        w.execute("SAVEPOINT park")
        try:
            self.desk.park(w, item_id, reason)
        except Exception as exc:  # noqa: BLE001 - the hold below stands in for the park
            w.execute("ROLLBACK TO park")
            log.error("storm: the review queue could not park %s (%s); holding session %s until it is decided",
                      item_id, getattr(exc, "message", exc), session_id)
            self._unparked.setdefault(session_id, set()).add(item_id)
        finally:
            w.execute("RELEASE park")

    def _person_replied(self, w: Writes, session_id: str, delivery: str | None) -> None:
        """Withdraw what the person's delivered message answers; a review-queue failure undoes only its own part."""
        w.execute("SAVEPOINT replied")
        try:
            self.desk.person_replied(w, session_id, delivery=delivery)
        except Exception as exc:  # noqa: BLE001 - the message goes through without it
            w.execute("ROLLBACK TO replied")
            log.error("storm: the review queue could not close what session %s's new message answers (%s)",
                      session_id, getattr(exc, "message", exc))
        finally:
            w.execute("RELEASE replied")

    async def list_sessions(self, *, chat: str | None = None, thread: str | None = None, role: str | None = None,
                            state: str | None = None, after_seq: int = 0, before_seq: int | None = None,
                            limit: int = 100) -> list[dict[str, Any]]:
        """Paged by seq, oldest first: the ``limit`` after ``after_seq``, or,
        with ``before_seq`` alone, the ``limit`` right before it."""
        if state is not None and state not in STATUSES:
            raise SessionRefused("bad_filter", f"state is one of {', '.join(STATUSES)}, not {state!r}.")
        if role is not None and role not in ROLES:
            raise SessionRefused("bad_filter", f"role is one of {', '.join(sorted(ROLES))}, not {role!r}.")
        backwards = before_seq is not None and after_seq == 0
        rows = await self.store.read(lambda conn: conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE (:chat IS NULL OR chat_id = :chat) "
            "AND (:thread IS NULL OR thread_ts = :thread) AND (:role IS NULL OR role = :role) "
            "AND (:state IS NULL OR status = :state) AND seq > :after AND (:before IS NULL OR seq < :before) "
            f"ORDER BY seq {'DESC' if backwards else 'ASC'} LIMIT :limit",
            {"chat": chat, "thread": thread, "role": role, "state": state, "after": after_seq,
             "before": before_seq, "limit": limit}).fetchall())
        holds = await self._holds(r[0] for r in rows)
        said = await self._said_waits(rows)
        return [self._view(r, holds.get(r[0]), said) for r in (reversed(rows) if backwards else rows)]

    async def get_sessions(self, session_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The views of these sessions, by id (unknown ids are left out)."""
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        found = await self.store.read(lambda conn: conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE id IN ({marks})", ids).fetchall())
        holds = await self._holds(ids)
        said = await self._said_waits(found)
        return {row[0]: self._view(row, holds.get(row[0]), said) for row in found}

    async def get_session(self, session_id: str) -> dict[str, Any]:
        row = await self.store.read(lambda conn: conn.execute(
            f"SELECT {_SESSION_COLUMNS} FROM sessions WHERE id = ?", (session_id,)).fetchone())
        if row is None:
            raise SessionNotFound(session_id)
        return self._view(row, (await self._holds([session_id])).get(session_id), await self._said_waits([row]))

    async def _said_waits(self, rows: Iterable[tuple]) -> dict[str, Wait]:
        """For each ``queued`` session of these view rows that this engine
        hasn't held back itself since it started (a restart forgets
        ``_queued``), the wait its last ``queued`` ``session`` event says."""
        ids = [r[0] for r in rows if r[_STATUS] == "queued" and r[0] not in self._queued]
        if not ids:
            return {}

        def read(conn) -> dict[str, Wait]:
            out: dict[str, Wait] = {}
            for session_id in ids:
                row = conn.execute(
                    "SELECT data FROM events WHERE session_id = ? AND type = 'session' "
                    "AND json_extract(data, '$.status') = 'queued' AND coalesce(json_extract(data, '$.reason'), '') "
                    "<> 'retired' ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
                wait = Wait.from_event(json.loads(row[0])) if row else None
                if wait is not None:
                    out[session_id] = wait
            return out
        return await self.store.read(read)

    def _waiting(self, session_id: str, status: str, said: Mapping[str, Wait] | None) -> dict[str, Any] | None:
        """The view's ``waiting``: what a ``queued`` session waits for, as
        this engine held it back, else as its last ``queued`` event says;
        None for any other state."""
        if status != "queued":
            return None
        wait = self._queued.get(session_id) or (said or {}).get(session_id)
        return wait.as_dict() if wait is not None else None

    async def status(self) -> dict[str, Any]:
        """The engine at a glance (ch 07 §11; ch 17 §2.7)."""
        def read(conn) -> dict[str, Any]:
            return {
                "by_state": dict(conn.execute("SELECT status, count(*) FROM sessions WHERE retired_at IS NULL "
                                              "GROUP BY status").fetchall()),
                "released": conn.execute("SELECT count(*) FROM sessions WHERE retired_at IS NULL AND "
                                         "status = 'cold' AND native_id IS NOT NULL").fetchone()[0],
                "queue": conn.execute("SELECT s.pool, w.priority, count(*) FROM wakes w JOIN sessions s ON "
                                      "s.id = w.session_id WHERE w.state = 'queued' GROUP BY s.pool, w.priority"
                                      ).fetchall(),
                "review_open": conn.execute("SELECT count(*), coalesce(sum(parked), 0) FROM review_items "
                                            "WHERE state = 'open'").fetchone(),
            }
        data = await self.store.read(read)
        holds = await self.store.read(self._read_holds())
        by_priority = {p: 0 for p in PRIORITY_RANK}
        by_pool: dict[str, int] = {}
        for pool, priority, count in data["queue"]:
            by_priority[priority] += count
            by_pool[pool] = by_pool.get(pool, 0) + count
        lives = list(self._live.values())
        return {
            "sessions": {"by_state": data["by_state"], "live": len(lives),
                         "warm": sum(1 for live in lives if live.idle), "released": data["released"],
                         "parked": data["by_state"].get("parked", 0), "held_back": sorted(self._survivors),
                         "paused": dict(self._paused), "store_failed": sorted(self._store_failed),
                         "backing_off": {s: {"why": b.why, "failed_starts": b.failed_starts,
                                             "until_next_message": b.not_before == math.inf}
                                         for s, b in self._backoff.items()},
                         "waiting_for_decision": {s: {"items": items, "why": _decision_wait(items)}
                                                  for s, (items, _expires) in holds.items()}},
            "queue": {"by_priority": by_priority, "by_pool": by_pool,
                      "waiting": {sid: wait.reason for sid, wait in self._queued.items()}},
            "pools": [p.as_dict() for p in sorted(self._pools.values(), key=lambda p: p.id)],
            "review": {"open": data["review_open"][0], "parked": data["review_open"][1]},
            "latency_ms": {"wake_to_start": _summary(self._wake_to_start),
                           "start_to_first_token": _summary(self._first_token)},
        }

    # ── what a LiveSession calls ─────────────────────────────────────────

    async def write(self, fn: Callable[[Writes], Any]) -> Any:
        """One transaction; the sessions it queued wakes for are admitted
        after the commit."""
        now = iso(self.clock.time())

        def run(tx) -> tuple[Any, set[str]]:
            w = Writes(tx, now)
            return fn(w), w.woken
        out, woken = await self.store.write(run)
        if woken:
            self.kick()
        return out

    async def spawn(self, argv, *, cwd: str, env: Mapping[str, str], label: str):
        return await self._spawner(argv, cwd=cwd, env=env, label=label)

    def reap_later(self, handle, key: tuple[int, int]) -> None:
        async def reap() -> None:
            await handle.wait()
            await self.write(lambda w: w.execute("DELETE FROM procs WHERE pid = ? AND start_ticks = ?", key))
        self._spawn(reap(), f"storm-reap:{key[0]}")

    def ephemeral(self, event: c.Event, epoch: int) -> None:
        for listener in self._listeners:
            try:
                listener.ephemeral(event, epoch)
            except Exception:  # noqa: BLE001 - a listener can't stop the record
                log.exception("storm: a listener failed on %s", type(event).__name__)

    def first_token(self, turn) -> None:
        self._first_token.append((turn.first_token - turn.started) * 1000)

    def index_row(self, live: LiveSession, totals: dict[str, int] | None = None) -> None:
        """Today's session-index row for this session (observation unchanged,
        ch 07 §11), written off the loop."""
        native_id = live.native_id
        if not native_id:
            return

        async def write() -> None:
            usage = totals if totals is not None else await self.store.read(
                lambda conn: records.usage_totals(conn, live.meta.id))
            ok = await asyncio.to_thread(write_index_row, session_id=live.meta.id, agent=live.meta.agent,
                                         cwd=live.spec.cwd, native_id=native_id, usage=usage,
                                         updated_ms=int(self.clock.time() * 1000))
            if not ok:
                log.warning("storm: no session-index row for %s (its folder %s has no project home)",
                            live.meta.id, live.spec.cwd)
        self._spawn(write(), f"storm-index:{live.meta.id}")

    def became_idle(self, live: LiveSession) -> None:
        """Idle now (ch 07 §2): recycle, release a process whose update
        cleared an override, or apply a pending effort, at once; otherwise
        release the process after ``IDLE_RELEASE_S``."""
        self._cancel_timer(live.meta.id)
        if not live.idle or self._closing:
            return
        if live.recycle or live.respawn or live.pending_effort is not None:
            self._spawn(self._at_idle(live), f"storm-idle:{live.meta.id}")
        else:
            self._timers[live.meta.id] = self.clock.call_later(
                IDLE_RELEASE_S, lambda: self._spawn(self._release(live, "idle"), f"storm-release:{live.meta.id}"))

    def became_busy(self, live: LiveSession) -> None:
        self._cancel_timer(live.meta.id)

    def runs_changed(self, live: LiveSession) -> None:
        """The session's sub-agents changed: its aggregate goes out at most
        once every ``RUNS_INTERVAL_S``, the first change at once and the
        ones after it together when the interval is up (a timer the change
        arms, never a poll)."""
        key = f"runs:{live.meta.id}:{live.epoch}"
        if key in self._timers:
            return                          # already due: it reads the counts when it fires
        wait = 0.0 if live.runs_sent_at is None else live.runs_sent_at + RUNS_INTERVAL_S - self.clock.monotonic()
        if wait <= 0:
            self._send_runs(live)
        else:
            self._timer(key, wait, lambda: self._send_runs(live))

    def _send_runs(self, live: LiveSession) -> None:
        live.runs_sent_at = self.clock.monotonic()
        running, waiting, tokens = live.runs_counts()
        aggregate = RunsAggregate(live.meta.id, live.meta.chat_id, live.meta.thread_ts, running, waiting, tokens)
        for listener in self._listeners:
            if not isinstance(listener, RunsListener):
                continue
            try:
                listener.runs(aggregate)
            except Exception:  # noqa: BLE001 - a listener can't stop the record
                log.exception("storm: a listener failed on %s's run aggregate", live.meta.id)

    def reconcile_runs(self, live: LiveSession) -> None:
        """Reconcile the session's runs with its CLI's files, off the pump."""
        self._spawn(live.reconcile_runs(), f"storm-runs:{live.meta.id}")

    async def turn_ended(self, live: LiveSession, outcome: Outcome, retryable: c.Error | None) -> None:
        """A turn's wakes are settled: a completed turn ends any backoff and
        its pool's overload; a retried one starts or grows the backoff, and
        an overload makes its pool warn (ch 07 §5.1)."""
        if outcome == "completed":
            self._backoff.pop(live.meta.id, None)
            if live.pool in self._overloaded:
                self._overloaded.discard(live.pool)
                await self._refresh_pool(live.pool)
        elif outcome == "retry":
            live.backed_off = True
            if live.took_input:
                self._retry_later(live.meta.id, retryable.code if retryable else "the CLI stopped")
            else:                           # it died before it took the message: a failed start
                await self._start_failed(live.meta.id, "its process ended before it took the message")
            if retryable is not None and live.pool not in self._overloaded:
                self._overloaded.add(live.pool)
                await self._refresh_pool(live.pool)
        self.became_idle(live)
        self.kick()

    def session_closed(self, live: LiveSession, *, unexpected: bool) -> None:
        """Its process is gone. One that ended on its own (a crash, even right
        after it started) backs the session off before the next start."""
        if self._live.get(live.meta.id) is live:
            del self._live[live.meta.id]
            self.advisory.forget_session(live.meta.id)
        self._cancel_timer(live.meta.id)
        if unexpected and not self._closing and not live.backed_off:
            if live.took_input:
                self._retry_later(live.meta.id, "its process ended")
            else:
                self._spawn(self._start_failed(live.meta.id, "its process ended before it took the message"),
                            f"storm-start-failed:{live.meta.id}")
        self.kick()

    def fenced(self, live: LiveSession) -> None:
        """Its epoch moved on: the process is stale. Nothing it says is kept;
        it is closed."""
        self._abandon(live, "fenced")

    def unusable(self, live: LiveSession) -> None:
        """The store failed recording it: nothing it does can be kept, so it
        is closed, and the session is held (not admitted) until a write
        settles it as boot recovery would: its running turn interrupted, its
        taken wakes handed back, on a new epoch. So those wakes never stay
        behind a newer turn."""
        self._abandon(live, "store_failed")
        self._store_failed.add(live.meta.id)
        self.run_later(f"store-retry:{live.meta.id}", STORE_RETRY_S,
                       lambda: self._settle_store_failed(live.meta.id))

    async def _settle_store_failed(self, session_id: str) -> None:
        if session_id not in self._store_failed or self._closing:
            return
        try:
            meta = await self.meta(session_id)

            def settle(w: Writes) -> None:
                epoch = w.execute("UPDATE sessions SET status = 'cold', epoch = epoch + 1, updated_at = ? "
                                  "WHERE id = ? RETURNING epoch", (w.now, session_id)).fetchone()[0]
                requeued: list[str] = []
                for (turn_id,) in w.execute("SELECT id FROM turns WHERE session_id = ? AND status = 'running'",
                                            (session_id,)).fetchall():
                    note = RESUME_NOTE.format(step=last_step(w.tx.conn, turn_id), why=STORE_FAILED)
                    w.execute("UPDATE turns SET status = 'interrupted', ended_at = ?, stop_reason = 'store_failed' "
                              "WHERE id = ?", (w.now, turn_id))
                    back, _ = hand_back(w.tx, turn_id, note, now=w.now, counts=False)   # not the message's fault
                    w.append("turn.finished", {"status": "interrupted", "reason": "store_failed",
                                               "wakes_requeued": back}, **meta.ids.columns(turn_id=turn_id,
                                                                                          epoch=epoch))
                    requeued += back
                for (item,) in w.execute("SELECT id FROM review_items WHERE session_id = ? AND state = 'open' "
                                         "AND parked = 0 AND native IS NOT NULL", (session_id,)).fetchall():
                    self.park_item(w, session_id, item, "process_ended")      # its call died with the process
                lost = run_records.lose(w, now=w.now, session_id=session_id).get(session_id, [])
                w.append("session", {"status": "cold", "reason": "store_failed", "wakes_requeued": requeued,
                                     "runs_lost": lost}, **meta.ids.columns(epoch=epoch))
            await self.write(settle)
        except Exception as exc:  # noqa: BLE001 - the store still fails: stay held, try again later
            log.warning("storm: session %s is still held: the store can't settle it yet (%s)", session_id,
                        getattr(exc, "message", exc))
            self.run_later(f"store-retry:{session_id}", STORE_RETRY_S,
                           lambda: self._settle_store_failed(session_id))
            return
        self._store_failed.discard(session_id)
        self.kick()

    def _abandon(self, live: LiveSession, reason: str) -> None:
        live.close_reason = live.close_reason or reason
        if self._live.get(live.meta.id) is live:
            del self._live[live.meta.id]
            self.advisory.forget_session(live.meta.id)
        if live.session is not None:
            self._spawn(live.session.close(), f"storm-{reason}:{live.meta.id}")

    async def rate_limit(self, live: LiveSession, event: c.RateLimit) -> None:
        """One window's report goes to the space advisory, the one source of
        usage facts: the pool follows from its change (``_usage_changed``)."""
        self.advisory.record_usage(live.meta.agent, live.account, event)

    async def credentials_changed(self, live: LiveSession) -> None:
        """A runtime saw a new login (the person reconnected, ch 07 §8). The
        account is read at every start anyway, so new processes start in the
        new account's pool; the processes that started before ``live`` did (and
        ``live``) hold the old login and are recycled at their next idle
        boundary. One started since has the new login and is left alone."""
        agent = live.meta.agent
        now_pool = await self._current_pool(agent)
        targets = [other for other in self._live.values()
                   if other.meta.agent == agent and other.attached_at <= live.attached_at and not other.recycle]
        if targets:
            await self._recycle(targets, lambda w, ids: w.append(
                "pool", {"pool": live.pool, "recycle": ids, "reason": "credentials_changed", "now": now_pool}))

    async def recycle(self, pick: Callable[[Meta], bool], record: Callable[[Writes, list[str]], None]) -> None:
        """Recycle each live process whose session ``pick`` takes at its next
        idle boundary, its conversation kept; ``record(w, ids)`` in the same
        transaction."""
        await self._recycle([live for live in self._live.values() if pick(live.meta) and not live.recycle], record)

    async def _recycle(self, targets: list[LiveSession], record: Callable[[Writes, list[str]], None]) -> None:
        ids = [live.meta.id for live in targets]

        def mark(w: Writes) -> None:
            w.tx.conn.executemany("UPDATE sessions SET recycle_pending = 1, updated_at = ? WHERE id = ?",
                                  [(w.now, s) for s in ids])
            record(w, ids)
        await self.write(mark)
        for live in targets:
            live.recycle = True
            if live.idle:
                self.became_idle(live)

    # ── admission ────────────────────────────────────────────────────────

    def kick(self) -> None:
        self._wakeup.set()

    async def _admission_loop(self) -> None:
        while True:
            await self._wakeup.wait()
            self._wakeup.clear()
            try:
                await self._admission_pass()
            except Exception:  # noqa: BLE001 - one failed pass must not stop admission
                log.exception("storm: an admission pass failed")

    async def _admission_pass(self) -> None:
        now_s = self.clock.time()

        read_holds = self._read_holds()

        def read(conn) -> tuple[list, dict, set[str]]:
            return (conn.execute(
                "SELECT w.session_id, w.priority, min(w.created_at), "
                "max(coalesce(json_extract(w.meta, '$.delivery') = 'now', 0)), "
                "max(coalesce(json_extract(w.meta, '$.delivery') = 'add', 0)) "
                "FROM wakes w JOIN sessions s ON s.id = w.session_id WHERE w.state = 'queued' "
                "AND s.retired_at IS NULL GROUP BY w.session_id, w.priority").fetchall(),
                read_holds(conn),
                # The person's own new message runs a session that waits on a decision: they are here.
                {r[0] for r in conn.execute(
                    f"SELECT DISTINCT session_id FROM wakes WHERE state = 'queued' AND {_NEW_PERSON_MESSAGE}")})
        rows, holds, person_waiting = await self.store.read(read)
        self._forget_unparked(holds)
        held_for_decision: set[str] = set()
        for session_id, (_items, expires) in holds.items():
            if session_id in person_waiting:
                continue
            held_for_decision.add(session_id)
            if (until := parse_ts(expires)) is not None:      # its expiry lets the session go
                self._timer(f"decision:{session_id}", max(0.0, until.timestamp() - now_s), self.kick)
        ready: dict[str, dict[str, Any]] = {}
        for session_id, priority, oldest, has_now, has_add in rows:
            entry = ready.setdefault(session_id, {"rank": admission.LOWEST_RANK, "oldest": oldest, "now": False,
                                                  "add": False, "later": None})
            entry["rank"] = min(entry["rank"], admission.effective_rank(priority, oldest, now_s))
            entry["oldest"] = min(entry["oldest"], oldest)
            entry["now"] |= bool(has_now)
            entry["add"] |= bool(has_add)
            if priority == "later":
                entry["later"] = oldest
        wanted = [s for s in ready if s not in self._survivors and s not in self._admitting
                  and s not in self._paused and s not in held_for_decision and s not in self._store_failed
                  and self._ready(s)]
        metas = await self._load_metas(wanted)
        current: dict[str, str] = {}            # agent → its current pool, read once a pass
        pools: dict[str, Pool] = {}             # each pool as it stands, computed once a pass

        async def current_pool(agent: str) -> str:
            if agent not in current:
                current[agent] = await self._current_pool(agent)
            return current[agent]

        async def pool_of(pid: str) -> Pool:
            if pid not in pools:
                pools[pid] = await self._refresh_pool(pid)
            return pools[pid]
        candidates = [(Candidate(s, ready[s]["rank"], ready[s]["oldest"], metas[s].project), ready[s], metas[s])
                      for s in wanted]
        by_id = {cand.session_id: (entry, meta) for cand, entry, meta in candidates}
        for cand in admission.fair_order(cand for cand, _, _ in candidates):
            entry, meta = by_id[cand.session_id]
            live = self._live.get(cand.session_id)
            if (hold := self.held(meta)) is not None:
                # The founder's stop or pause: nothing starts, steers or interrupts. The halt that came with
                # it ends a process; a cold session waits, saying why.
                if live is None:
                    said = founder_hold(hold)
                    await self._wait(cand.session_id, Wait("founder", hold.until, None, said, said))
                continue
            pool = await pool_of(live.pool if live is not None else await current_pool(meta.agent))
            if not pool.admits(cand.rank) and pool.state == "warn" and (born := parse_ts(entry["later"])):
                # Held back as `later`: look again when it ages into `next`.
                self._timer(f"aging:{cand.session_id}", admission.AGING_S - (now_s - born.timestamp()), self.kick)
            if live is not None:
                self._admit_live(live, entry, cand, pool)
                continue
            if (lack := self._unavailable.get(meta.agent)) is not None:
                self._recheck_runtime(meta.agent)
                await self._wait(cand.session_id, Wait("runtime", None, None, lack[1], lack[1]))
                continue
            if not pool.admits(cand.rank):
                await self._wait(cand.session_id, pool.wait())
                continue
            if self._starting >= admission.MAX_STARTING:
                continue
            wait = self._next_spawn - self.clock.monotonic()
            if wait > 0:
                self._timer("spawn", wait, self.kick)
                continue
            self._next_spawn = self.clock.monotonic() + admission.SPAWN_INTERVAL_S
            self._starting += 1
            self._admit(cand.session_id, starting=True)

    def _admit_live(self, live: LiveSession, entry: Mapping[str, Any], cand: Candidate, pool: Pool) -> None:
        """A wake for a session with a process. While a turn runs, ``now``
        interrupts it and ``add`` joins it where the runtime steers (ch 07
        §4.2); everything else waits for the input's end. Between an input's
        turns (a worker's end has woken the CLI's own, no sub-agent left)
        there is no turn to join or interrupt yet: all of it waits, ``add``
        and ``now`` for that turn. With no turn but a live sub-agent, a wake
        starts a turn of its own, as with no input open. Nothing joins a
        turn whose pool is closed or held by the paid gate (its halt is
        coming, if the gate holds it).

        An idle process whose pool is closed or paid can't take the wake until
        a reset or the person's choice, and a new login only reaches it at a
        turn boundary (ch 07 §8), which a closed pool never starts: it is
        released now, as its idle release would later. The session then waits
        cold like any other, saying why, and starts in the current account's
        pool, so a reconnect runs it at once (§0.94)."""
        if live.facts.starting or live.facts.stopping or live.ended or live.between_turns:
            return                  # its end (or the CLI's next turn), when it comes, admits again
        if live.facts.turn is not None:
            if entry["now"] and live.interrupted_turn != live.facts.turn.id and live.meta.id not in self._admitting:
                self._admitting.add(live.meta.id)
                task = self._spawn(self._interrupt_for_now(live), f"storm-admit-now:{live.meta.id}")
                task.add_done_callback(lambda _t: self._admitted(live.meta.id, False))
            elif (entry["add"] and _steers(live) and live.unsteered_turn != live.facts.turn.id
                  and pool.state not in admission.HOLDS):
                self._admit(live.meta.id)
            return
        if pool.admits(cand.rank):
            self._admit(live.meta.id)
        elif pool.state in admission.HOLDS and live.idle:
            self._admitting.add(live.meta.id)          # the next pass sees it cold
            task = self._spawn(self._release(live, "idle"), f"storm-release:{live.meta.id}")
            task.add_done_callback(lambda _t: self._admitted(live.meta.id, False))

    def _admit(self, session_id: str, *, starting: bool = False) -> None:
        self._admitting.add(session_id)
        self._queued.pop(session_id, None)
        task = self._spawn(self._run_admission(session_id), f"storm-admit:{session_id}")
        task.add_done_callback(lambda _t: self._admitted(session_id, starting))

    def _admitted(self, session_id: str, starting: bool) -> None:
        self._admitting.discard(session_id)
        if starting:
            self._starting -= 1
        self.kick()

    async def _run_admission(self, session_id: str) -> None:
        live = self._live.get(session_id)
        attached = live is None             # a start runs the checks before its process opens
        if attached:
            live = await self._attach(session_id)
            if live is None:
                return
        async with live.lock:
            if live.ended or live.between_turns:
                return              # the CLI's next turn or the input's end admits again
            steering = live.facts.turn.id if live.facts.turn is not None else None
            if steering is not None and live.unsteered_turn == steering:
                return              # its CLI didn't take a message into this turn: the turn's end admits
            wakes, untold = await self.store.read(lambda conn: (conn.execute(
                "SELECT id, envelope, meta, created_at, reason FROM wakes WHERE session_id = ? AND state = 'queued' "
                "ORDER BY rowid", (session_id,)).fetchall(), conn.execute(
                "SELECT runs_lost_untold FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]))
            if steering is not None:
                wakes = [w for w in wakes if json.loads(w[2]).get("delivery") == "add"]
            if not wakes:
                return
            if any(_new_person_message(w) for w in wakes) and not await self._person_moved_on(live):
                return
            if steering is None and not attached:
                await self._before_turn(live.meta, live.spec)
            notes = () if steering is not None else await self._turn_notes(live.meta, live.spec)
            # The pump doesn't take the lock: a worker's end (the gap) or the
            # CLI's own turn may have come during the awaits above. Nothing is
            # sent on a stale look (no `add` filter, no check before a turn);
            # that change admits again (`_admitted` kicks a new pass).
            if live.ended or live.between_turns or (live.facts.turn.id if live.facts.turn else None) != steering:
                return
            if live.idle and (live.respawn or live.recycle):
                return                  # closing this process admits the queued input again
            if self.held(live.meta) is not None or self._compute(live.pool).state in admission.HOLDS:
                # The founder stopped or paused it, or its pool came to a hold, during the awaits above:
                # nothing is sent, and a process started for this input is released, as a halt would.
                if attached:
                    await live.close(STOP_CLOSE)
                return
            try:
                await live.send(_input(wakes, untold, image_types=_image_types(live), notes=notes),
                                [w[0] for w in wakes], told_lost=untold)
            except c.RuntimeFailure as exc:
                await self._send_failed(live, exc, [w[0] for w in wakes], steering=steering)
                return
            except records.StaleEpoch as exc:
                log.warning("storm: session %s moved to a new epoch while sending (%s); closing the stale process",
                            session_id, exc)
                live.stale = True
                self.fenced(live)
                return
            if steering is None:
                self._notes_delivered(live.meta)
        now = self.clock.time()
        for _wid, _text, _meta, created, _reason in wakes:
            if (stamp := parse_ts(created)) is not None:
                self._wake_to_start.append(max(0.0, now - stamp.timestamp()) * 1000)

    async def _person_moved_on(self, live: LiveSession) -> bool:
        """The person wrote to a session that waits on a decision: they have
        moved on, so its items whose call is gone are withdrawn as
        superseded, before their message reaches the agent (one action, one
        item: if the agent still needs it, it asks again). False if that
        failed: nothing is sent, the wakes wait (fail closed)."""
        session_id = live.meta.id
        unparked = sorted(self._unparked.get(session_id, ()))

        def withdraw(w: Writes) -> None:
            if w.execute("SELECT 1 FROM review_items WHERE session_id = ? AND state = 'open' AND parked = 1 LIMIT 1",
                         (session_id,)).fetchone():
                self.desk.supersede(w, session_id, by=PERSON_MESSAGE)
            for item in unparked:
                if w.execute("SELECT 1 FROM review_items WHERE id = ? AND state = 'open'", (item,)).fetchone():
                    self.desk.withdraw(w, item, "superseded")
        try:
            await live.write(withdraw)
        except Exception as exc:  # noqa: BLE001 - a decision could still replay the action: don't run
            log.error("storm: could not withdraw the items session %s waits on (%s); its message waits",
                      session_id, getattr(exc, "message", exc))
            return False
        if self._unparked.get(session_id) is not None:
            self._unparked[session_id] -= set(unparked)
            if not self._unparked[session_id]:
                del self._unparked[session_id]
        return True

    async def _attach(self, session_id: str) -> LiveSession | None:
        """Start a process for a cold session in its agent's current account's
        pool: a new epoch (everything an older process might still say is
        fenced off), the preparers (a thread's worktree), then the runtime
        opens it, resuming the CLI's own session. A retryable failure backs
        off; one that is not waits for the person's next message, and so does
        a stored spec that no longer passes ``check()`` and the preset's
        ``requires`` (ch 01 §6): it is never opened."""
        meta = await self.meta(session_id)
        row = await self.store.read(lambda conn: conn.execute(
            "SELECT spec, requires, native_id, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone())
        spec_json, requires_json, native_id, epoch = row
        spec = spec_from_json(spec_json)
        runtime = self._runtimes(meta.agent)
        account = await self._read_account(meta.agent)
        pool = pool_id(meta.agent, account)
        # The comms token is bound to the epoch this attach starts (ch 07 §9.2).
        token = secrets.token_urlsafe(TOKEN_BYTES) if wants_session_token(spec) else None

        def bump(w: Writes) -> int | None:
            if w.execute("SELECT retired_at FROM sessions WHERE id = ?", (session_id,)).fetchone()[0] is not None:
                return None             # retired meanwhile: its successor has its wakes
            records.fence(w, session_id, epoch)
            new = w.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ? RETURNING epoch",
                            (session_id,)).fetchone()[0]
            if token is not None:
                # The previous epoch's token stays known (its process gets 409 epoch_stale); older ones go.
                w.execute("DELETE FROM comms_tokens WHERE session_id = ? AND epoch < ?", (session_id, new - 1))
                w.execute("INSERT INTO comms_tokens (sha256, session_id, epoch, created_at) VALUES (?, ?, ?, ?)",
                          (token_digest(token), session_id, new, w.now))
            records.set_status(w, meta.ids, "starting", new)
            return new
        epoch = await self.write(bump)
        if epoch is None:
            return None
        live = LiveSession(self, meta, runtime, spec, epoch, native_id, pool, account=account,
                           session_token=token) if runtime else None
        try:
            if live is None:
                raise c.RuntimeFailure("unsupported", f"{meta.agent} has no storm runtime in this server")
            _admit(runtime, live.spec, json.loads(requires_json), meta.agent)     # SpecRefused: not retryable
            for preparer in self._preparers:
                await preparer.prepare(self, meta, live.spec)
            await self._before_turn(meta, live.spec)
            self._live[session_id] = live
            async with live.lock:           # an update or Stop meanwhile waits for the process
                await live.attach()
        except asyncio.CancelledError:
            self._live.pop(session_id, None)        # the runtime discards what it started
            self.advisory.forget_session(session_id)
            raise
        except Exception as exc:  # noqa: BLE001 - any failure to open leaves the session cold, retried or held
            self._live.pop(session_id, None)
            self.advisory.forget_session(session_id)    # its process (if one started) isn't the session's now
            message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            needs = _runtime_needs(exc)
            lacks = needs is not None and await self._runtime_lacks(meta.agent, needs)
            # A runtime that reads as usable again had a passing gap (its CLI replaced mid-update): start again.
            retryable = needs is not None or (getattr(exc, "retryable", True) if isinstance(exc, c.RuntimeFailure)
                                              else True)
            log.warning("storm: session %s could not open (%s): %s", session_id,
                        "waiting for its runtime" if lacks else "retrying" if retryable
                        else "waiting for the next message", message)

            def failed(w: Writes) -> None:
                records.fence(w, session_id, epoch)
                records.set_status(w, meta.ids, "cold", epoch, {"reason": "open_failed", "error": message,
                                                                "retryable": retryable})
            with contextlib.suppress(Exception):
                await self.write(failed)
            if lacks:
                waits = "its CLI to be installed" if needs == "installed" else "its sign-in"
                self._unavailable[meta.agent] = (needs, f"{meta.agent} waits for {waits} ({message})")
                self._rechecked[meta.agent] = self.clock.monotonic()
                self.kick()
            elif retryable:
                await self._start_failed(session_id, message)
            else:
                self._hold_for_person(session_id, message)
            return None
        return live

    async def _before_turn(self, meta: Meta, spec: c.SessionSpec) -> None:
        """The checks before a turn starts. They only report (ch 16 §11.2),
        so one that fails is logged and the turn starts anyway."""
        for check in self._checks:
            try:
                await check.before_turn(self, meta, spec)
            except Exception:  # noqa: BLE001 - a report that failed never holds a turn back
                log.exception("storm: a check before %s's turn failed; the turn starts", meta.id)

    async def _turn_notes(self, meta: Meta, spec: c.SessionSpec) -> tuple[str, ...]:
        """What a new turn's input starts with (``ports.TurnNote``): each
        note bounded by ``NOTE_WAIT_S``; one that fails or is late is
        logged and left out."""
        if not self._notes:
            return ()
        since = await self.store.read(lambda conn: conn.execute(
            "SELECT COALESCE((SELECT MAX(started_at) FROM turns WHERE session_id = ?), "
            "(SELECT created_at FROM sessions WHERE id = ?))", (meta.id, meta.id)).fetchone()[0])
        if not since:
            return ()
        out = []
        for provider in self._notes:
            try:
                text = await asyncio.wait_for(provider.note(self, meta, spec, since), NOTE_WAIT_S)
            except Exception:  # noqa: BLE001 - a note is never a reason not to start (TimeoutError included)
                log.warning("storm: a note for %s's turn failed or was late; the turn starts without it",
                            meta.id, exc_info=True)
                continue
            if text:
                out.append(text)
        return tuple(out)

    def _notes_delivered(self, meta: Meta) -> None:
        for provider in self._notes:
            try:
                provider.delivered(meta)
            except Exception:  # noqa: BLE001 - a note's bookkeeping never fails a sent turn
                log.warning("storm: a note provider failed to record %s's delivery", meta.id, exc_info=True)

    async def _send_failed(self, live: LiveSession, exc: c.RuntimeFailure, wake_ids: list[str], *,
                           steering: str | None = None) -> None:
        """``send`` refused: the wakes were never handed to a turn, so they
        stay queued, unless they can never be sent (dropped, with the
        reason). A limit closes the pool; a message the CLI didn't take into
        its running turn (``steering``: that turn) waits for the turn's end,
        which admits it as a new turn, and nothing is steered into that turn
        again; any other failure that may pass backs the session off (ch 07
        §5.1), and one that won't waits for the person's next message,
        saying why: never an immediate retry."""
        log.warning("storm: sending to session %s failed: %s", live.meta.id, exc.message)
        if exc.code == "rate_limited":
            # The runtime's own word on a limit, reported as any other (a window it doesn't name).
            self.advisory.record_usage(live.meta.agent, live.account, c.RateLimit(
                session=live.meta.id, ts=iso(self.clock.time()), seq=0, status="limited",
                resets_at=iso(exc.retry_at.timestamp()) if exc.retry_at else None))
            await self._refresh_pool(live.pool)
        elif exc.code in ("unsupported", "spec_refused"):
            def drop(w: Writes) -> None:
                w.tx.conn.executemany("UPDATE wakes SET state = 'dropped', done_at = ? WHERE id = ? AND "
                                      "state = 'queued'", [(w.now, wid) for wid in wake_ids])
                scrub(w.tx, wake_ids)
                w.append("session", {"status": live.status(), "reason": "input_refused", "error": exc.message,
                                     "wakes_dropped": wake_ids}, **live.meta.ids.columns(epoch=live.epoch))
            await live.write(drop)
        elif exc.code == "process_died":
            live.dying = True           # not again: the pump records the end, then it starts afresh
        elif steering is not None:
            live.unsteered_turn = steering
        elif exc.retryable:
            self._retry_later(live.meta.id, exc.message)
        else:
            self._hold_for_person(live.meta.id, exc.message)
            await live.write(lambda w: w.append("session", {"status": live.status(), "reason": "send_failed",
                                                            "error": exc.message},
                                                **live.meta.ids.columns(epoch=live.epoch)))

    async def _interrupt_for_now(self, live: LiveSession) -> None:
        """"Send now": interrupt the running turn; its end admits the wakes.
        The check at delivery can pass with no turn running yet, so the
        background runs the interrupt would stop are checked again here, as it
        acts (§0.68): if no queued ``now`` confirmed that count, nothing is
        stopped and those wakes are added to the turn instead (ch 07 §4.2)."""
        async with live.lock:
            turn = live.facts.turn
            if turn is None or live.interrupted_turn == turn.id or self.held(live.meta) is not None:
                return                          # the founder's halt ends a held turn; "now" starts nothing
            urgent = await self.store.read(lambda conn: conn.execute(
                "SELECT id, json_extract(meta, '$.confirmed_runs') FROM wakes WHERE session_id = ? "
                "AND state = 'queued' AND json_extract(meta, '$.delivery') = 'now'", (live.meta.id,)).fetchall())
            if not urgent or live.facts.turn is not turn:
                return                          # taken, or the turn ended meanwhile: its end admits the wakes
            count = _runs_an_interrupt_stops(live)
            if count and all(confirmed != count for _id, confirmed in urgent):
                log.info("storm: a send-now for session %s would stop %d unconfirmed background run(s); "
                         "added to the turn instead", live.meta.id, count)
                def demote(w: Writes) -> None:
                    added = [r[0] for wake_id, _confirmed in urgent for r in w.execute(
                        "UPDATE wakes SET meta = json_set(meta, '$.delivery', 'add') WHERE id = ? AND state = 'queued' "
                        "RETURNING id", (wake_id,)).fetchall()]
                    if added:           # said, so the person sees it joined the turn and nothing was stopped
                        w.append("session", {"status": live.status(), "reason": NOW_BECAME_ADD, "wakes": added,
                                             "runs": count}, **live.meta.ids.columns(epoch=live.epoch))
                await self.write(demote)
                return
            live.interrupted_turn = turn.id      # once per turn: the engine's view of it may lag
            await live.stop(by=None)

    def stop_forged_turn(self, live: LiveSession, turn: Turn) -> None:
        """``turn``'s output opened one of XO's own message tags (plan W8):
        interrupt it at once, the turn only, off the event loop's handler."""
        self._spawn(self._stop_forged_turn(live, turn), f"storm-authority:{live.meta.id}")

    async def _stop_forged_turn(self, live: LiveSession, turn: Turn) -> None:
        async with live.lock:
            if live.facts.turn is turn and turn.stopped_by is None:
                live.interrupted_turn = turn.id
                await live.stop(by="forged_authority")

    def cut_turn(self, live: LiveSession, turn: Turn) -> None:
        """Its agent ended ``turn`` itself and its model went on in it
        (plan W5): interrupt it at once, the turn only, as "send now" does.
        It is recorded stopped by ``TURN_ENDED``. Background runs the
        runtime's interrupt would stop with it are spared, as "send now"
        spares them: the turn goes on, and comms still refuses its calls."""
        self._spawn(self._cut_turn(live, turn), f"storm-turn-ended:{live.meta.id}")

    async def _cut_turn(self, live: LiveSession, turn: Turn) -> None:
        async with live.lock:
            if live.facts.turn is not turn or turn.stopped_by is not None:
                return                          # it ended meanwhile, or a Stop is ending it
            count = _runs_an_interrupt_stops(live)
            if count:
                log.info("storm: session %s's agent went on after ending its turn; not interrupted, which would also "
                         "stop %d background run(s)", live.meta.id, count)
                return
            turn.stopped_by = TURN_ENDED
            live.interrupted_turn = turn.id
            await live.stop(by=None)

    # ── backoff and holds ────────────────────────────────────────────────

    def _ready(self, session_id: str) -> bool:
        backoff = self._backoff.get(session_id)
        return backoff is None or backoff.not_before <= self.clock.monotonic()

    def _retry_later(self, session_id: str, why: str, *, failed_starts: int | None = None) -> None:
        last = self._backoff.get(session_id)
        delay = min(RETRY_MAX_S, last.delay * 2 if last and last.delay else RETRY_FIRST_S)
        jittered = delay * random.uniform(1 - RETRY_JITTER, 1 + RETRY_JITTER)
        starts = failed_starts if failed_starts is not None else (last.failed_starts if last else 0)
        self._backoff[session_id] = _Backoff(self.clock.monotonic() + jittered, delay, why, starts)
        self._timer(f"retry:{session_id}", jittered, self.kick)

    async def _start_failed(self, session_id: str, why: str) -> None:
        """A start failed (retryably). After ``MAX_FAILED_STARTS`` in a row the
        session waits for the person, saying why; it tries again on their next
        message."""
        last = self._backoff.get(session_id)
        count = (last.failed_starts if last else 0) + 1
        if count < MAX_FAILED_STARTS:
            self._retry_later(session_id, why, failed_starts=count)
            return
        message = (f"Couldn't start this session's CLI {count} times in a row ({why}). Fix that, then send a "
                   "message to try again.")
        self._hold_for_person(session_id, message, failed_starts=count)
        meta = await self.meta(session_id)

        def say(w: Writes) -> None:
            status, epoch = w.execute("SELECT status, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()
            w.append("session", {"status": status, "reason": "start_failed", "error": message},
                     **meta.ids.columns(epoch=epoch))
        await self.write(say)

    def _hold_for_person(self, session_id: str, why: str, *, failed_starts: int = 0) -> None:
        """No retry until the person sends again (or changes the session)."""
        self._backoff[session_id] = _Backoff(math.inf, 0.0, why, failed_starts)
        self._cancel_timer(f"retry:{session_id}")

    def _clear_hold(self, session_id: str) -> None:
        backoff = self._backoff.get(session_id)
        if backoff is not None and backoff.not_before == math.inf:
            del self._backoff[session_id]

    async def _set_paused(self, session_id: str, reason: str | None, also: Callable[[Writes], None] | None) -> None:
        meta = await self.meta(session_id)

        def save(w: Writes) -> None:
            status, epoch = w.execute("SELECT status, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()
            w.execute("UPDATE sessions SET paused = ?, updated_at = ? WHERE id = ?", (reason, w.now, session_id))
            w.append("session", {"status": status, "reason": "paused" if reason else "resumed",
                                 **({"why": reason} if reason else {})}, **meta.ids.columns(epoch=epoch))
            if also is not None:
                also(w)
        # The in-memory pause changes with the write that records it (as a
        # session's facts do), so no admission pass slips between the two.
        before = self._paused.get(session_id)
        if reason is None:
            self._paused.pop(session_id, None)
        else:
            self._paused[session_id] = reason
        try:
            await self.write(save)
        except BaseException:
            if before is None:
                self._paused.pop(session_id, None)
            else:
                self._paused[session_id] = before
            raise

    async def _wait(self, session_id: str, wait: Wait) -> None:
        """A cold session with a ready wake that a gate holds back waits as
        ``queued``, saying why (ch 07 §2): its ``session`` event carries the
        wait (``waiting``) and, for older readers, its sentence (``reason``).
        Only a session still unretired, not starting or running, with a
        queued wake goes ``queued``: one retired, started or emptied during
        the admission pass's awaits is left as it is (a retired one would
        otherwise stay ``queued`` for good: nothing admits it again)."""
        if self._queued.get(session_id) == wait:
            return
        meta = await self.meta(session_id)

        def queue(w: Writes) -> bool:
            row = w.execute("SELECT status, retired_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if (row is None or row[1] is not None or row[0] in BUSY_STATES
                    or w.execute("SELECT 1 FROM wakes WHERE session_id = ? AND state = 'queued' LIMIT 1",
                                 (session_id,)).fetchone() is None):
                return False
            records.set_status(w, meta.ids, "queued", _epoch_of(w, session_id),
                               {"reason": wait.reason, "waiting": wait.as_dict()})
            return True
        if await self.write(queue):
            self._queued[session_id] = wait

    async def _release(self, live: LiveSession, reason: str) -> None:
        async with live.lock:
            if live.idle and self._live.get(live.meta.id) is live:
                await live.close(reason)

    async def _at_idle(self, live: LiveSession) -> None:
        async with live.lock:
            if not live.idle or self._live.get(live.meta.id) is not live:
                return
            if live.recycle or live.respawn:
                await live.close("recycle" if live.recycle else "updated")
                return
            effort, live.pending_effort = live.pending_effort, None
            await live.update(effort=effort)
        self.became_idle(live)

    # ── retention (ch 08 §6) ─────────────────────────────────────────────

    async def _prune(self) -> None:
        await retention.prune(self.store, self.lock, now=self.clock.time())

    # ── pools ────────────────────────────────────────────────────────────

    async def _current_pool(self, agent: str) -> str:
        """The pool a process of ``agent`` started now runs in: its account is
        read each time (``describe()`` keeps its probes, so this is cheap), so a
        reconnect while nothing runs moves new work to the new account."""
        return pool_id(agent, await self._read_account(agent))

    async def _read_account(self, agent: str) -> str | None:
        runtime = self._runtimes(agent)
        try:
            info = await runtime.describe() if runtime is not None else None
        except c.RuntimeFailure as exc:
            log.info("storm: %s's account is unknown (%s)", agent, exc.message)
            return None
        return info.account if info is not None and info.logged_in else None

    async def refresh_pools(self, pool_ids: Iterable[str] | None = None) -> list[Halted]:
        """Recompute these pools (by default every pool this engine knows),
        and halt the live sessions of each one the paid gate holds on known
        facts (the threshold watcher, plan W3): they then wait in admission
        until the reset or the founder's answer. Returns the halts."""
        ids = pool_ids if pool_ids is not None else [*self._pools, *(live.pool for live in self._live.values())]
        halted: list[Halted] = []
        for pid in dict.fromkeys(ids):
            if (await self._refresh_pool(pid)).halts:
                halted += await self._halt_pool(pid)
        return halted

    def _usage_changed(self, snapshot: space_advisory.Snapshot,
                       changed: frozenset[space_advisory.AccountId]) -> None:
        """The advisory's listener: the pools of the accounts whose usage
        facts changed are recomputed, and only those (its version also rises
        with each sample of the machine)."""
        if self._closing:
            return
        for agent in list(self._unavailable):
            self._runtime_read(agent, snapshot.runtimes.get(agent))
        if changed:
            self._spawn(self.refresh_pools(sorted(pool_id(agent, account) for agent, account in changed)),
                        "storm-pools")

    async def _runtime_lacks(self, agent: str, needs: str) -> bool:
        """Whether a fresh read of ``agent``'s runtime confirms it lacks ``needs``; False when it can't be read."""
        facts = await self.advisory.read_runtime(agent, RUNTIME_READ_S)
        return facts is not None and not getattr(facts, needs)

    def _recheck_runtime(self, agent: str) -> None:
        """Work waits on ``agent``'s unavailable runtime: read it again every ``RUNTIME_RECHECK_S`` while it waits."""
        due = self._rechecked.get(agent, -math.inf) + RUNTIME_RECHECK_S - self.clock.monotonic()
        if due > 0:
            if f"runtime:{agent}" not in self._timers:
                self._timer(f"runtime:{agent}", due, self.kick)
            return
        self._rechecked[agent] = self.clock.monotonic()

        async def read() -> None:
            self._runtime_read(agent, await self.advisory.read_runtime(agent, RUNTIME_READ_S))
            if agent in self._unavailable:
                self._timer(f"runtime:{agent}", RUNTIME_RECHECK_S, self.kick)
        self._spawn(read(), f"storm-runtime:{agent}")

    def _runtime_read(self, agent: str, facts: Any) -> None:
        """Facts read of ``agent``'s runtime: once it has what it lacked, its waiting sessions start."""
        lack = self._unavailable.get(agent)
        if lack is None or facts is None or not getattr(facts, lack[0]):
            return
        del self._unavailable[agent]
        self._rechecked.pop(agent, None)
        self._cancel_timer(f"runtime:{agent}")
        log.info("storm: %s's runtime is usable again; its waiting sessions start", agent)
        self.kick()

    def _compute(self, pid: str) -> Pool:
        """The pool as it stands now (``admission.standing``): the advisory's
        facts for its account, as of now, the founder's paid intent and
        answers, and what the engine saw (an overload). Each window's value
        is kept as the lower bound that stands once the advisory's fact
        ages out, until that window's reset."""
        agent, account = pool_agent(pid), pool_account(pid)
        now_s = self.advisory.now()
        facts = self.advisory.live_usage.account(agent, account)
        windows = admission.windows_now(facts, self._last.get(pid, {}), now_s)
        self._last[pid] = {name: w for name, w in windows.items() if w.ends is not None}
        mode = intents.paid_mode(pid, self._intents, now_s)
        return admission.standing(pid, windows, facts.paid if facts is not None else space_advisory.Paid(),
                                  mode=mode.value if mode is not None else intents.PAID_DEFAULT,
                                  answers=self._answers,
                                  overloaded=pid in self._overloaded, now_s=now_s)

    async def _refresh_pool(self, pid: str) -> Pool:
        """Recompute the pool and act on what changed: its row and ``pool``
        event (its state, reset or reason), the founder's question for this
        window under ``ask`` (asked once: its subject), and a look again when
        its hold may end by itself."""
        async with self._pool_lock(pid):
            pool = self._compute(pid)
            before = self._pools.get(pid, Pool(pid))
            changed = (pool.state, pool.resets_at, pool.reason) != (before.state, before.resets_at, before.reason)
            # Asked as the pool comes to it: a review queue that can't take the question leaves it held, unasked.
            ask = _paid_ask(pool, self._credits(pid)) if pool.subject is not None and changed else None
            # A question this pool no longer stands on (the founder changed the mode, its window reset) is settled.
            settled = [subject for subject, said in self._answers.items() if said == "open"
                       and subject.startswith(f"{admission.PAID_SUBJECT}{pid}:") and subject != pool.question]
            if changed:
                asked: list[str] = []

                def save(w: Writes) -> None:
                    w.execute("INSERT INTO pools (id, state, resets_at, updated_at) VALUES (?, ?, ?, ?) "
                              "ON CONFLICT (id) DO UPDATE SET state = excluded.state, "
                              "resets_at = excluded.resets_at, updated_at = excluded.updated_at",
                              (pid, pool.state, pool.resets_at, w.now))
                    w.append("pool", {"pool": pid, "state": pool.state, "resets_at": pool.resets_at,
                                      "reason": pool.reason, "was": before.state})
                    if ask is not None:
                        _try(w, "usage", lambda: asked.append(self.desk.open(w, ask)))
                    for subject in settled:
                        for (item,) in w.execute("SELECT id FROM review_items WHERE subject = ? AND state = 'open'",
                                                 (subject,)).fetchall():
                            self.desk.withdraw(w, item, "settled")
                await self.write(save)
                for subject in settled:
                    self._answers.pop(subject, None)
                if asked:
                    self._answers[ask.subject] = "open"
            self._pools[pid] = pool
            self._look_again(pid, pool)
        if changed:
            self.kick()             # what it admits changed, or why its sessions wait did
        return pool

    def _look_again(self, pid: str, pool: Pool) -> None:
        """Recompute a pool that isn't open when its hold may end by itself:
        at the soonest reset of its windows, when a paid question's answer
        lapses (an allowance's end), or when the founder's paid intent over it
        lapses. An unknown ends when a read lands (the advisory's change)."""
        now_s = self.advisory.now()
        times = [] if pool.state == "open" else [
            *(w.ends for w in pool.windows.values() if w.ends is not None),
            *([when.timestamp()] if pool.state == "paid" and (when := parse_ts(pool.resets_at)) else []),
            *(when.timestamp() for scope, scope_id in (("pool", pid), intents.SPACE)
              if (intent := self._intents.get((scope, scope_id, "paid"))) is not None
              and (when := parse_ts(intent.until)) is not None)]
        ahead = [t for t in times if t > now_s]
        if not ahead:
            self._cancel_timer(f"pool:{pid}")
            return
        self._timer(f"pool:{pid}", min(ahead) - now_s,
                    lambda: self._spawn(self.refresh_pools([pid]), f"storm-pool:{pid}"))

    async def _halt_pool(self, pid: str) -> list[Halted]:
        """The paid gate holds the pool on known facts: each of its live
        sessions is halted (``halt``, by the engine), and a turn a halt cut
        short leaves its session one held note saying so, which arrives
        once the pool admits work again."""
        sessions = [s for s, live in self._live.items() if live.pool == pid and s not in self._halting]
        if not sessions:
            return []
        self._halting.update(sessions)
        try:
            done = await asyncio.gather(*(self.halt(s, reason=PAID_HALT, by=ENGINE) for s in sessions),
                                        return_exceptions=True)
        finally:
            self._halting.difference_update(sessions)
        halted: list[Halted] = []
        for session_id, result in zip(sessions, done):
            if isinstance(result, BaseException):
                log.error("storm: halting %s at its pool's paid-usage hold failed: %r", session_id, result)
            else:
                halted.append(result)
        cut = [h for h in halted if h.interrupted and h.turn_id]
        if cut:
            def note(w: Writes) -> None:
                for h in cut:
                    text = RESUME_NOTE.format(step=last_step(w.tx.conn, h.turn_id), why=PAID_HALTED)
                    w.wake(h.session_id, Wake(id=f"paid:{h.turn_id}", text=text, reason="paid", origin="system"))
            await self.write(note)
        log.warning("storm: pool %s is held at paid usage (%s); %d session(s) halted", pid,
                    self._pools[pid].reason, len(halted))
        return halted

    def _pool_lock(self, pool_id: str) -> asyncio.Lock:
        """The lock each recompute of ``pool_id`` and its write hold."""
        lock = self._pool_locks.get(pool_id)
        if lock is None:
            lock = self._pool_locks[pool_id] = asyncio.Lock()
        return lock

    # ── restarts and survivors ───────────────────────────────────────────

    async def _park_restarted(self, items: Sequence[str]) -> None:
        """The calls a restart left held are parked through the review queue
        (the decision then comes back as a grant and a wake)."""
        if not items:
            return

        def park(w: Writes) -> None:
            for item in items:
                row = w.execute("SELECT session_id FROM review_items WHERE id = ?", (item,)).fetchone()
                self.park_item(w, row[0] if row else "", item, "restart")
        await self.write(park)

    async def _say_held_back(self, session_id: str, pid: int | None = None) -> None:
        meta = await self.meta(session_id)
        why = (f"a process from before the restart (pid {pid}) may still run for this session, or it may be another "
               "Space's (a copied store names its processes); if it is this Space's, stop it, then send again"
               if pid else "a process from before the restart may still run for this session")
        def say(w: Writes) -> None:
            status, epoch = w.execute("SELECT status, epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()
            w.append("session", {"status": status, "reason": "held_back", "error": why},
                     **meta.ids.columns(epoch=epoch))
        await self.write(say)

    async def _reconcile_restarted(self, session_ids: Sequence[str]) -> None:
        """Boot's run reconcile (ch 14 §2.2), after recovery made every
        working run ``lost``: runs only the CLI's files show are stored too,
        as ``lost``, since their process is gone and nothing says how they
        ended. Only for the process recovery fenced: a session re-admitted
        meanwhile (a new epoch) has a live process whose runs are its own.
        One session at a time; the runtime reads the files off the loop."""
        marks = ", ".join("?" * len(session_ids))
        rows = await self.store.read(lambda conn: conn.execute(
            f"SELECT id, native_id, epoch FROM sessions WHERE id IN ({marks}) AND native_id IS NOT NULL ORDER BY id",
            tuple(session_ids)).fetchall())
        for session_id, native_id, epoch in rows:
            await self._store_lost_runs(await self.meta(session_id), native_id, epoch)

    async def _store_lost_runs(self, meta: Meta, native_id: str, recovered_epoch: int) -> None:
        runtime = self._runtimes(meta.agent)
        if runtime is None or meta.id in self._live:
            return
        try:
            infos = await runtime.list_runs(native_id)
        except c.RuntimeFailure as exc:
            log.info("storm: session %s's runs weren't reconciled after the restart (%s)", meta.id, exc.message)
            return

        def found(w: Writes) -> None:
            if _epoch_of(w, meta.id) == recovered_epoch:
                run_records.found(w, meta.ids, infos, epoch=recovered_epoch, native_id=native_id,
                                  state_of=lambda _run: "lost")
        await self.write(found)

    async def _recheck_survivor(self, session_id: str) -> None:
        """A message for a held-back session: is the old process gone now?"""
        rows = await self.store.read(lambda conn: conn.execute(
            "SELECT pid, start_ticks FROM procs WHERE session_id = ?", (session_id,)).fetchall())
        belongs = own_work(self.store)
        left = [(pid, ticks) for pid, ticks in rows if not await reap_orphan(pid, ticks, belongs=belongs)]
        if left:
            await self._say_held_back(session_id, left[0][0])
            return
        await self.write(lambda w: w.execute("DELETE FROM procs WHERE session_id = ?", (session_id,)))
        self._survivors.discard(session_id)
        self.kick()

    # ── plumbing ─────────────────────────────────────────────────────────

    def _committed(self, events: list[StoredEvent]) -> None:
        for event in events:
            if event.type == "intent":
                self._mirror(event.data)
            elif event.type == "review.decided" and str(event.data.get("subject")).startswith(admission.PAID_SUBJECT):
                self._answers[event.data["subject"]] = event.data["decision"]["decision"]   # the founder's answer
            elif event.type == "review.withdrawn":
                self._release_withdrawn(event.data)
            elif event.type == "session" and event.data.get("status") != "queued":
                self._queued.pop(event.session_id, None)    # no longer waiting as it said: a wait says it again
            elif event.type == "comms.call" and event.data.get("ends_turn"):
                # Heard before the call returns, so before the CLI has its result (``Store.write``).
                live = self._live.get(event.session_id)
                if live is not None and live.epoch == event.epoch:
                    live.ended_itself(event.turn_id)
        for listener in self._listeners:
            try:
                listener.committed(events)
            except Exception:  # noqa: BLE001 - a listener can't undo a commit
                log.exception("storm: a listener failed after seq %s", events[-1].seq)

    def _release_withdrawn(self, withdrawn: Mapping[str, Any]) -> None:
        """Deny a call still held for a just-withdrawn item, since its decision can no longer come."""
        item = withdrawn.get("id")
        for live in self._live.values():
            held = live.held_by_item(item) if item else None
            if held is not None and not held.future.done():
                self._spawn(live.release(held, withdrawn), f"storm-withdrawn:{item}")
                return

    def _mirror(self, change: Mapping[str, Any]) -> None:
        """Keep the intents' snapshot as the store has them, from one
        committed ``intent`` event (it carries the whole row)."""
        key = (change["scope"], change["scope_id"], change["key"])
        if change["action"] == "clear":
            self._intents.pop(key, None)
        else:
            self._intents[key] = Intent(*key, change["value"], change["until"], change["cites"], change["set_at"])

    def _spawn(self, coro: Awaitable[Any], name: str) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("storm: task %s failed", task.get_name(), exc_info=task.exception())

    def _timer(self, key: str, delay: float, callback: Callable[[], None]) -> None:
        self._cancel_timer(key)

        def fire() -> None:
            self._timers.pop(key, None)
            callback()
        self._timers[key] = self.clock.call_later(delay, fire)

    def run_later(self, key: str, delay: float, work: Callable[[], Awaitable[Any]]) -> None:
        """Run ``work()`` as an engine task after ``delay`` seconds of the
        engine's clock (a timer shutdown cancels)."""
        self._timer(key, delay, lambda: self._spawn(work(), f"storm-{key}"))

    def _cancel_timer(self, key: str) -> None:
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _runtime_or_refuse(self, agent: str) -> c.Runtime:
        runtime = self._runtimes(agent)
        if runtime is None:
            raise SessionRefused("no_runtime", f"{agent} has no storm runtime in this server.")
        return runtime

    async def _validate(self, runtime: c.Runtime, features: Mapping[str, c.FeatureSupport], spec: c.SessionSpec,
                        model: str | None, effort: str | None, mode: str | None) -> Catalog | None:
        """Refuse a change the runtime can't take; the catalog read for a
        model or effort, else None."""
        catalog = None
        if model is not None or effort is not None:
            try:
                catalog = await self.catalogs.read(runtime)
            except c.RuntimeFailure as exc:
                raise SessionRefused("runtime_unavailable", exc.message, status=503) from exc
            if model is not None and catalog.model(model) is None:
                raise SessionRefused("unsupported_model", f"{model} isn't one of {runtime.name}'s models: "
                                                          f"{', '.join(sorted(m.id for m in catalog.models))}.")
            if effort is not None and catalog.problem(model or spec.model, effort) is not None:
                efforts = catalog.efforts(model or spec.model)
                raise SessionRefused("unsupported_effort", f"Effort {effort} isn't offered here: "
                                                           f"{', '.join(efforts) or 'none'}.")
        if mode is not None:
            modes = features.get("permissions.mode", c.FeatureSupport()).values
            if mode not in modes:
                raise SessionRefused("unsupported_permission_mode", f"{mode} isn't a mode of {runtime.name}: "
                                                                    f"{', '.join(modes)}.")
        return catalog

    def _view(self, row: tuple, decision_items: list[str] | None = None,
              said: Mapping[str, Wait] | None = None) -> dict[str, Any]:
        (session_id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, native_id, status, epoch, recycle,
         paused, retired_at, created_at, updated_at) = row
        spec = json.loads(spec)
        live = self._live.get(session_id)
        turn = live.facts.turn if live else None
        runtime = self._runtimes(agent)
        running = live.session.running() if live and live.session else None
        return {
            "id": session_id, "seq": seq, "chat_id": chat_id, "thread_ts": thread_ts, "role": role,
            "preset": preset, "agent": agent, "pool": pool, "model": spec.get("model"), "effort": spec.get("effort"),
            "effort_label": self.catalogs.label(agent, spec.get("model"), spec.get("effort")),
            "permission_mode": (spec.get("permissions") or {}).get("mode"), "cwd": spec.get("cwd"),
            "native_id": native_id, "state": status, "epoch": epoch, "recycle_pending": bool(recycle),
            "paused": paused, "retired_at": retired_at, "created_at": created_at, "updated_at": updated_at,
            "running": {"model": running[0], "effort": running[1], "effort_label": self.catalogs.label(agent, *running)}
            if running else None,
            "current_turn": {"id": turn.id, "origin": turn.origin} if turn else None,
            "live_runs": len(live.facts.runs) if live else 0,
            # An agent is running: a turn or its start or stop, or a sub-agent working on after its turn ended.
            # A queued session runs nothing: it says what it waits for instead (``waiting``).
            "busy": status in BUSY_STATES or bool(live and live.background_runs()),
            "waiting": self._waiting(session_id, status, said),
            "held": len(live.facts.held) if live else 0,
            "held_items": live.held_items() if live else [],
            # Parked items it waits on: its queued work runs with the decision (a new message runs at once).
            "waiting_for_decision": {"items": decision_items, "why": _decision_wait(decision_items)}
            if decision_items else None,
            # A coordinator is replaced when its context fills only where its runtime says at what size
            # (chats/recycle.py); otherwise only on an XO upgrade or an agent switch. None: not a
            # coordinator, never replaced.
            "replaced_when_full": native(runtime.features().features if runtime else {}, "context.replace_at")
            if role.endswith("-coordinator") else None,
        }


#: The session states in which its agent is running (xo-coworker reads "Working" from ``busy`` only).
#: ``queued`` isn't one: a gate holds it back with no process, and its view's ``waiting`` says why.
BUSY_STATES = frozenset({"starting", "running", "stopping"})

#: Where a view row (``_SESSION_COLUMNS``) has the session's status.
_STATUS = 10
_SESSION_COLUMNS = ("id, seq, chat_id, thread_ts, role, preset, agent, pool, spec, native_id, status, epoch, "
                    "recycle_pending, paused, retired_at, created_at, updated_at")


def _try(w: Writes, name: str, fn: Callable[[], Any]) -> None:
    """Run a collaborator's part of a transaction under a savepoint: if it
    fails, only its own writes are undone, and the rest of the change
    commits."""
    w.execute(f"SAVEPOINT {name}")
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - its failure is logged; the engine's own change stands
        w.execute(f"ROLLBACK TO {name}")
        log.warning("storm: the review queue could not %s: %s", name, getattr(exc, "message", exc))
    finally:
        w.execute(f"RELEASE {name}")


_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.EACCES, errno.ENOEXEC, errno.ETXTBSY})


def _runtime_needs(exc: BaseException) -> str | None:
    """The runtime fact a failed start lacked (``installed`` or ``signed_in``); None for any other failure."""
    if isinstance(exc, c.RuntimeFailure):
        return {"cli_missing": "installed", "auth_required": "signed_in"}.get(exc.code)
    if isinstance(exc, OSError) and exc.errno in _MISSING_ERRNOS:
        return "installed"
    return None


def _admit(runtime: c.Runtime, spec: c.SessionSpec, requires: Iterable[str], agent: str) -> c.SupportReport:
    """ch 01 §6's safety rule for a spec about to be stored or opened: the
    runtime's ``check()``, then every feature the preset ``requires`` must be
    enforced by the CLI or the host, never the prompt or nothing. Raises
    ``SpecRefused``."""
    report = runtime.check(spec)
    weak = [f for f in requires
            if (item := report.weakest(f)) is None or item.enforced_by in ("prompt", "none")
            or item.support in ("ignored", "refused")]
    if weak:
        raise c.SpecRefused(f"{agent} can't enforce {', '.join(weak)} for this session, so it would rest on the "
                            "prompt alone; choose another agent.", report)
    return report


def _changed(spec: c.SessionSpec, changes: Mapping[str, Any]) -> c.SessionSpec:
    """``spec`` with an update's model, effort and permission mode."""
    return replace(spec, model=changes.get("model", spec.model), effort=changes.get("effort", spec.effort),
                   permissions=replace(spec.permissions, mode=changes.get("permission_mode", spec.permissions.mode)))


def _runs_an_interrupt_stops(live: LiveSession) -> int:
    """The background runs interrupting the turn would stop as well: none
    where the runtime's interrupt spares them."""
    interrupt = live.features().get("interrupt")
    return live.background_runs() if interrupt is not None and interrupt.behaviour == STOPS_RUNS else 0


def _steers(live: LiveSession) -> bool:
    return steered(live.features())


def steered(features: Mapping[str, c.FeatureSupport]) -> bool:
    """Whether a runtime with these features joins a message sent mid-turn to the running turn."""
    entry = features.get("send_while_running")
    return entry is not None and entry.behaviour == "steered"


def _image_types(live: LiveSession) -> frozenset[str]:
    """The image types the runtime takes as image input (``input.images``)."""
    entry = live.features().get("input.images")
    return frozenset(entry.values) if entry is not None and entry.support in ("native", "emulated") else frozenset()


def _images(metas: list[dict], image_types: frozenset[str]) -> tuple[str, ...]:
    """The wakes' images the runtime can take: its types, still on disk as a
    regular file, within ``IMAGE_INPUT_MAX_BYTES``. One it can't stays a path
    in the envelope; a missing one is never an error that fails the turn."""
    out: list[str] = []
    for path in dict.fromkeys(p for m in metas for p in m.get("images") or ()):
        if mimetypes.guess_type(path)[0] not in image_types:
            continue
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= IMAGE_INPUT_MAX_BYTES:
            out.append(path)
    return tuple(out)


#: Heads the background wakes that share a turn with the person's message.
BACKGROUND = ("[Background: news from XO's records that came in with the message above. Answer that message; "
              "use this where it bears on your answer, and raise it only where it changes what the person must "
              "do or decide.]")


def _input(wakes: list[tuple], runs_lost: int = 0, *, image_types: frozenset[str] = frozenset(),
           notes: Sequence[str] = ()) -> c.UserInput:
    """Several queued wakes go into one turn, in order, each its own marked
    block (ch 07 §4.1). The turn is the person's when any of its wakes is;
    then its background wakes (``Wake.background``) follow the rest as
    context, under ``BACKGROUND``. Sub-agents lost since the agent last
    heard (``runs_lost``) are said first (ch 14 §5.3), then the turn's notes
    (``ports.TurnNote``). Images
    the wakes carry go as image input where the runtime takes them
    (``image_types``)."""
    metas = [json.loads(w[2]) for w in wakes]
    origin = "person" if any(m.get("origin") == "person" for m in metas) else \
        "system" if all(m.get("origin") == "system" for m in metas) else "wake"
    contexts = [m["context"] for m in metas if m.get("context")]
    aside = [w for w, m in zip(wakes, metas) if m.get("background")] if origin == "person" else []
    text = _blocks([w for w in wakes if w not in aside])
    if aside:
        text = f"{text}\n\n{BACKGROUND}\n\n{_blocks(aside, 'background ')}"
    if notes:
        text = "\n\n".join((*notes, text))
    if runs_lost:
        text = f"{run_records.untold_note(runs_lost)}\n\n{text}"
    return c.UserInput(text=text, origin=origin, context="\n\n".join(contexts) or None,
                       images=_images(metas, image_types) if image_types else ())


def _blocks(wakes: list[tuple], label: str = "") -> str:
    """Wakes' envelopes, each a marked block; a lone unlabelled one as it is."""
    if len(wakes) == 1 and not label:
        return wakes[0][1] or ""
    return "\n\n".join(f"[{label}{n} of {len(wakes)}: {reason}]\n{envelope or ''}"
                       for n, (_id, envelope, _meta, _created, reason) in enumerate(wakes, 1))


def _new_person_message(wake: tuple) -> bool:
    meta = json.loads(wake[2])
    return wake[0].startswith("msg:") and meta.get("origin") == "person" and not meta.get("handed_back")


def _decision_wait(items: list[str]) -> str:
    return f"waiting for your decision on {', '.join(items)}"


def runtime_package(runtime: c.Runtime) -> str:
    """The package a runtime's class lives in: every module of it logs under
    this name, so its logs are redacted like storm's."""
    module = type(runtime).__module__
    return getattr(sys.modules.get(module), "__package__", None) or module


def _decision_text(call: CallRef, decision: Decision) -> str:
    if call.kind == "question":
        answers = "; ".join(f"{q}: {a}" for q, a in (decision.answers or {}).items())
        return f"The person answered your question ({call.summary}): {answers or 'no answer'}."
    if decision.allow:
        return f"The person allowed {call.summary}. Run it again."
    note = f" Their note: {decision.message}" if decision.message else ""
    return f"The person denied {call.summary}.{note}"


def _paid_ask(pool: Pool, credits: float | None = None) -> Ask:
    """The founder's question on a pool the paid gate holds under ``ask``:
    one per window (its subject), or per allowance for an account with no
    window. Its words say what the hold is about (``Pool.cause``)."""
    agent = pool_agent(pool.id)
    used = max((w.utilization or 0.0 for w in pool.windows.values()), default=0.0)
    until = f"until {pool.resets_at}" if pool.resets_at else "for now"
    if pool.cause == admission.PAID_UNKNOWN:
        said = (f"XO can't tell whether your {agent} account would go on to paid usage"
                + (f" (it has used {used:.0%} of a usage window)" if used else "") + ".")
    elif pool.cause == admission.PAID_IN_USE and not pool.windows:
        said = f"Your {agent} account bills every token (an API key, with no usage window)."
    elif pool.cause == admission.PAID_IN_USE:
        said = f"Your {agent} account is on paid usage."
    else:
        said = f"Your {agent} account has used {used:.0%} of a usage window and can go on to paid usage."
    return Ask(kind="usage", pool=pool.id, subject=pool.subject, resets_at=pool.resets_at,
               title=f"{said} Continue, paying as it goes, {until}, or wait?",
               facts={"agent": agent, "cause": pool.cause, "used": round(used, 4) if pool.windows else None,
                      "credits": credits, "login": "subscription" if pool.windows else "api_key"})


def _epoch_of(w: Writes, session_id: str) -> int:
    return w.execute("SELECT epoch FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def _summary(samples: deque[float]) -> dict[str, Any]:
    if not samples:
        return {"count": 0, "p50": None, "p95": None}
    ordered = sorted(samples)
    return {"count": len(ordered), "p50": round(statistics.median(ordered)),
            "p95": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))])}
