"""Chats and threads: the conversation layer on the engine and the store
(design ch 11). Workspace and project chats, their timelines, the sessions
that speak for them (one live coordinator per chat), threads and their
sessions, hops, chat memory.

The comms tools (``storm/comms/``) are how agents act on it; the routes
(``routers/cowork_agent/storm/``) are how the person does. Every change is one
engine transaction (``engine.write``, or ``create_session``'s ``also`` when it
starts a session), with its events. A session's agent is chosen once, at
creation, and kept for life (ch 10 §3): the conversation's pin, else the
active agent; it must have a storm runtime and be logged in, or creation
fails plainly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, TypeVar

from services import project_management
from services.cowork_agent import project_layout
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import health as runtime_health, personas, presets, runtime_policy
from services.cowork_agent.storm.chats import attachments, recycle, router as chat_router, rows
from services.cowork_agent.storm.engine import runtime_providers
from services.cowork_agent.storm.comms.tools import server_for
from services.cowork_agent.storm.engine import Engine, EngineUnavailable, IntentRefused, Writes
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs
from services.cowork_agent.storm.engine.specs import spec_from_json
from services.cowork_agent.storm.presets import Intelligence, PresetContext
from services.cowork_agent.storm.presets.common import DEFAULT_SETTING, persona_record
from services.cowork_agent.storm.worktrees import place
from services.errors import ServiceError
from services.periodic import run_forever
from services.cowork_agent.registry.agent_registry import default_runtime, resolve_runtime

T = TypeVar("T")
log = logging.getLogger(__name__)

#: The coordinator role and preset of each chat kind.
COORDINATOR = {rows.WORKSPACE: ("workspace-coordinator", "workspace_coordinator"),
               rows.PROJECT: ("project-coordinator", "project_coordinator")}

_PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
#: How much of a project's description the coordinators are shown.
DESCRIPTION_MAX = 300
README_LINES = 12

#: How many times a thread's start is built again when the permission mode
#: changes under it, before it is refused.
PERMISSION_RETRIES = 3

_chats: "Chats | None" = None


class ChatRefused(ServiceError):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(code, message, status=status)


class _SettingMoved(Exception):
    """The saved permission mode changed while a thread's start was built:
    its transaction rolls back and the start is built again."""


def chat_permissions(conn, chat_id: str) -> str | None:
    """The project's saved permission mode, None when unset (Auto)."""
    row = conn.execute("SELECT permissions FROM intelligence WHERE scope = 'chat' AND scope_id = ?",
                       (chat_id,)).fetchone()
    return row[0] if row else None


def live_coordinator(conn, chat_id: str) -> str | None:
    """The chat's live coordinator session, if it has one (store read)."""
    row = conn.execute("SELECT id FROM sessions WHERE chat_id = ? AND role LIKE '%-coordinator' AND retired_at IS NULL "
                       "ORDER BY seq DESC LIMIT 1", (chat_id,)).fetchone()
    return row[0] if row else None


def project_folders() -> list[str]:
    """Every direct, non-hidden sub-folder of the projects root: each is a
    project with a chat (ch 11 §1). Blocking."""
    root = project_layout.xo_projects_root()
    try:
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


def valid_project_name(name: str) -> bool:
    """A new project's folder name: one safe segment (letters, digits, ``-``
    and ``_``), as a runtime key must be."""
    return bool(_PROJECT_NAME.fullmatch(name))


def project_pid(name: str) -> str | None:
    """The project's pid from its ``.xo/project.json``, once it has one. Blocking."""
    meta = project_layout.load_project(name) or {}
    pid = meta.get("pid")
    return str(pid) if pid and not meta.get("_template") else None


def describe_project(name: str) -> str:
    """One line about a project: its ``project.json`` description, else the
    start of its README. Blocking."""
    meta = project_layout.load_project(name) or {}
    if meta.get("description"):
        return str(meta["description"])[:DESCRIPTION_MAX]
    for readme in ("README.md", "README", "PROJECT.md"):
        try:
            lines = (project_layout.project_dir(name) / readme).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = " ".join(line.strip("# ").strip() for line in lines.splitlines()[:README_LINES] if line.strip())
        if text:
            return text[:DESCRIPTION_MAX]
    return ""


def pid_keys(pids: Mapping[str, str | None], holders: Mapping[str, str]) -> dict[str, str | None]:
    """The pid each project folder's chat is keyed by. A pid two folders
    hold (a copied project keeps its ``.xo/project.json``) stays with the
    folder whose chat already has it, else the first by name; the others are
    keyed by their folder name, so a copy never shares its original's chat."""
    keys: dict[str, str | None] = {}
    for name, pid in pids.items():
        sharing = sorted(n for n, p in pids.items() if p is not None and p == pid)
        keeper = holders.get(pid) if holders.get(pid) in sharing else (sharing[0] if sharing else None)
        keys[name] = pid if pid is not None and name == keeper else None
    return keys


async def read_catalog(runtime: c.Runtime, catalogs: Catalogs | None = None) -> Catalog:
    """The runtime's catalog, kept in ``catalogs`` (the engine's); ``ChatRefused`` (503) when its models can't be
    read now."""
    try:
        return await (catalogs or Catalogs()).read(runtime)
    except c.RuntimeFailure as exc:
        raise ChatRefused("runtime_unavailable", f"{runtime.name}'s models can't be read now ({exc.message})",
                          status=503) from exc


async def check_pin(runtime: c.Runtime, pin: Mapping[str, Any], wanted: Mapping[str, Any],
                    catalogs: Catalogs | None = None) -> dict[str, Any]:
    """The person's chat pin after ``wanted`` (ch 10 §3.3), checked and as
    stored: a pinned model must be one of the runtime's, and an effort one it
    offers for that model. A picked model is stored as picked (an alias as
    its model, at the effort it implies), the CLI's own-choice row and None as
    no model, and a model that takes no effort drops the effort an earlier
    pin left (one sent with it is refused). A kept effort a newly picked
    model doesn't list becomes its default (``effort_reset`` in the result)."""
    model, effort = wanted.get("model", pin.get("model")), wanted.get("effort", pin.get("effort"))
    if model is None and effort is None:
        return dict(wanted)
    try:
        catalog = await read_catalog(runtime, catalogs)
    except ChatRefused as exc:
        raise ChatRefused(exc.code, f"{exc.message}; try again shortly.", status=exc.status) from exc
    found = catalog.model(model)
    reset = None
    if "effort" not in wanted and found is not None and not found.takes_effort:
        effort = None
    elif "effort" not in wanted and "model" in wanted:
        effort = catalog.resolve(model, None)[1] or effort          # an alias's level, else the pin's kept effort
        if (reset := catalog.reset(model, effort)) is not None:
            effort = reset["to"]                                    # not refused: the new model's default, said so
    problem = catalog.problem(model, effort)
    if problem == "unsupported_model":
        raise ChatRefused(problem, f"{model} isn't one of {runtime.name}'s models: "
                                   f"{', '.join(sorted(m.id for m in catalog.models))}.")
    if problem == "unsupported_effort":
        raise ChatRefused(problem, f"Effort {effort} isn't offered here: "
                                   f"{', '.join(catalog.efforts(model)) or 'none'}.")
    stored = dict(wanted)
    if "model" in wanted:
        stored["model"], run_effort, _takes = catalog.running(model, effort)
        if "effort" not in wanted and run_effort != pin.get("effort"):
            stored["effort"] = run_effort                           # dropped, an alias's level, or reset
    return {**stored, "effort_reset": reset} if reset is not None else stored


#: How a thread that runs on its preset's default model and effort says so,
#: on the thread and to whoever chose (§0.105).
ON_DEFAULT = "so this thread runs on the default model and effort"


async def routed_intelligence(runtime: c.Runtime, chosen: Intelligence, *, refuse_wrong: bool,
                              unchosen: str | None, catalogs: Catalogs | None = None) -> tuple[Intelligence, str | None]:
    """The chosen model and effort of a new thread, as it will run (§0.105,
    ch 11 §3.3): taken whole when the agent's catalog has it, as a pin is.
    A model left out runs None (the CLI's own); ``unchosen`` is why a
    caller that may leave the choice out (an unsure decision model) did. A
    choice the catalog lacks is refused with its choices when
    ``refuse_wrong`` (an agent's create_task); otherwise (a router, a
    continuation, a job's try) none of it is used and the thread runs on its
    preset's default, the second value saying why. An unreadable or empty
    catalog runs the default with that note either way."""
    if chosen.model is None and chosen.effort is None:
        return chosen, f"{unchosen}, {ON_DEFAULT}." if unchosen else None
    try:
        catalog = await read_catalog(runtime, catalogs)
    except ChatRefused as exc:
        return Intelligence(), f"{exc.message}, {ON_DEFAULT}."
    if not catalog.models:
        return Intelligence(), f"{catalog.agent} lists no models now, {ON_DEFAULT}."
    problem = catalog.problem(chosen.model, chosen.effort)
    if problem is not None and refuse_wrong:
        if problem == "unsupported_model":
            raise ChatRefused(problem, f"The model {chosen.model} isn't one of {catalog.agent}'s; choose one of "
                                       f"{', '.join(m.id for m in catalog.offered())}, or leave model out for its "
                                       "default.")
        model = catalog.resolve(chosen.model, None)[0]
        raise ChatRefused(problem, f"Effort {chosen.effort} isn't offered with {model or 'the default model'}; "
                                   f"it takes {', '.join(catalog.efforts(model)) or 'no effort'}.")
    if problem is not None:
        wrong = (f"The model {chosen.model} isn't one of {catalog.agent}'s" if problem == "unsupported_model" else
                 f"Effort {chosen.effort} isn't offered with {chosen.model or 'the default model'}")
        return Intelligence(), f"{wrong}, {ON_DEFAULT}; {catalog.agent} offers {catalog.describe()}."
    return Intelligence(*catalog.running(chosen.model, chosen.effort)), None


#: How long a coordinator's tool listing, or a decision model's routing,
#: waits for the thread agent's catalog. A cold models probe can take a
#: minute, and an agent CLI waits only about 30 s for an MCP server to start:
#: a coordinator must never start without its comms. The read runs on.
CATALOG_WAIT_S = 5.0
#: What a thread's agent is asked to do, in the sentence that refuses one.
THREAD_PURPOSE = "run a thread"

#: Who stops a removed project's running turns.
REMOVAL = "xo"


class Chats:
    def __init__(self, engine: Engine, queue: Any) -> None:
        self.engine = engine
        self.queue = queue                      # the review queue: asks open items through it
        from services.cowork_agent.storm.chats.deletion import PAUSE_REASON
        engine.held_pauses.add(PAUSE_REASON)    # a deleted thread runs again only through its restore
        self._locks: dict[str, asyncio.Lock] = {}
        self._memory_locks: dict[str, asyncio.Lock] = {}
        self._permissions_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._stopped = False
        self._catalog_reads: dict[str, asyncio.Task] = {}   # per agent, the bounded readers' one shared read
        self._on_retired: list[Callable[[str], Awaitable[None]]] = []
        self._sweeper: asyncio.Task | None = None
        self._purger: asyncio.Task | None = None
        self.keeper = None
        self.notices = None
        self.runtime_changes = None

    def thread_resolved(self, w: Writes, chat_id: str, ts: str) -> None:
        """In the resolving write, withdraw what the thread still asks, since nothing is owed any more."""
        if self.queue is not None:
            self.queue.thread_resolved(w, chat_id, ts)

    def on_retired(self, listener: Callable[[str], Awaitable[None]]) -> None:
        """Hear each chat retired with its project, once its sessions are
        stopped (the jobs naming it are turned off)."""
        self._on_retired.append(listener)

    def off_retired(self, listener: Callable[[str], Awaitable[None]]) -> None:
        if listener in self._on_retired:
            self._on_retired.remove(listener)

    # ── its own work ─────────────────────────────────────────────────────

    def spawn(self, work: Awaitable[Any], name: str) -> asyncio.Task | None:
        """A task the conversation owns (an input's follow-up, a decision
        model's routing): logged if it fails, cancelled at shutdown; none
        starts after it (None)."""
        if self._stopped:
            if asyncio.iscoroutine(work):
                work.close()
            return None
        task = asyncio.ensure_future(work)
        task.set_name(f"storm-chats:{name}")
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("storm chats: %s failed", task.get_name(), exc_info=task.exception())

    def start_sweep(self) -> None:
        """Start the hourly attachments sweep and the deleted-thread purge, each as its own background task."""
        from services.cowork_agent.storm.chats import deletion
        self._sweeper = asyncio.ensure_future(run_forever(
            "storm attachments sweep", lambda: attachments.sweep_all(self),
            interval_s=lambda: attachments.SWEEP_INTERVAL_S, startup_delay_s=attachments.SWEEP_FIRST_S, logger=log))
        self._sweeper.set_name("storm-chats:attachments-sweep")
        self._purger = asyncio.ensure_future(run_forever(
            "storm deleted threads' purge", lambda: deletion.purge_due(self),
            interval_s=lambda: deletion.PURGE_EVERY_S, startup_delay_s=deletion.PURGE_FIRST_S, logger=log))
        self._purger.set_name("storm-chats:deleted-threads-purge")

    async def stop(self) -> None:
        self._stopped = True
        if self.keeper is not None:
            await self.keeper.stop()
        for listener in (self.notices, self.runtime_changes):
            if listener is not None:
                listener.stop()
        sweeper = [t for t in (self._sweeper, self._purger) if t is not None]
        for task in [*self._tasks, *sweeper]:
            task.cancel()
        await asyncio.gather(*self._tasks, *sweeper, return_exceptions=True)

    # ── chats ────────────────────────────────────────────────────────────

    async def chat(self, chat_id: str) -> dict[str, Any]:
        found = await self.engine.store.read(lambda conn: rows.get_chat(conn, chat_id))
        if found is None:
            raise ChatRefused("chat_not_found", f"There is no chat {chat_id!r}. List them with GET /api/chat/chats.",
                              status=404)
        return found

    async def workspace(self) -> dict[str, Any]:
        found = await self.engine.store.read(
            lambda conn: conn.execute(f"SELECT {rows.CHAT_COLUMNS} FROM chats WHERE kind = 'workspace'").fetchone())
        return rows.chat_view(found) if found else await self.engine.write(rows.workspace_chat)

    async def project(self, name: str) -> dict[str, Any]:
        """The chat of the project folder ``name``, created the first time."""
        if name not in await asyncio.to_thread(project_folders):
            raise ChatRefused("no_such_project", f"There is no project {name!r} in the workspace.", status=404)
        pid = (await self.pid_keys())[name]
        known = await self.engine.store.read(lambda conn: conn.execute(
            f"SELECT {rows.CHAT_COLUMNS} FROM chats WHERE kind = 'project' AND project_pid = ? AND project_name = ?",
            (pid or name, name)).fetchone())
        if known is not None:
            return rows.chat_view(known)
        chat, _created = await self.engine.write(lambda w: rows.project_chat(w, name=name, pid=pid))
        return chat

    async def pid_keys(self) -> dict[str, str | None]:
        """Every project folder's chat key (``pid_keys``)."""
        pids = await asyncio.to_thread(lambda: {n: project_pid(n) for n in project_folders()})
        holders = await self.engine.store.read(lambda conn: dict(conn.execute(
            "SELECT project_pid, project_name FROM chats WHERE kind = 'project'").fetchall()))
        return pid_keys(pids, holders)

    @staticmethod
    def writable(chat: Mapping[str, Any]) -> None:
        """A retired chat (its project removed through XO) is read-only."""
        if chat.get("retired_at"):
            raise ChatRefused("chat_retired", "This chat's project was removed, so the chat is kept read-only. Start "
                                              "the work in a current project's chat.", status=409)

    async def retire_project(self, name: str, pid: str | None) -> str | None:
        """The project ``name`` was removed through XO (§0.102): retire its
        chat, the chat's live sessions and their open review items in one
        transaction, then stop their running turns and release their
        processes. Its pid finds its chat only while no remaining folder
        holds that pid (a removed copy must not retire its original's).
        Returns the chat's id, or None when it had none."""
        if pid is not None and pid in await asyncio.to_thread(lambda: {project_pid(n) for n in project_folders()}):
            pid = None

        def retire(w: Writes) -> tuple[str, list[str]] | None:
            retired = rows.retire_project_chat(w, name=name, pid=pid)
            if retired is not None and self.queue is not None:
                marks = ", ".join("?" * len(retired[1]))
                for (item,) in w.execute(f"SELECT id FROM review_items WHERE state = 'open' AND session_id IN "
                                         f"({marks})", retired[1]).fetchall():
                    self.queue.withdraw(w, item, "retired")
            return retired
        retired = await self.engine.write(retire)
        if retired is None:
            return None
        chat_id, sessions = retired
        # Nothing more runs in a removed project: the stops go out together, and one that fails
        # still leaves every process released.
        stops = await asyncio.gather(*(self.engine.stop(sid, by=REMOVAL) for sid in sessions), return_exceptions=True)
        for session_id, stop in zip(sessions, stops):
            if isinstance(stop, BaseException):
                log.warning("storm chats: stopping session %s of removed project %s failed: %s", session_id, name,
                            stop)
            self.engine.retired(session_id)
        log.info("storm chats: chat %s retired with its removed project %s", chat_id, name)
        for listener in self._on_retired:
            try:
                await listener(chat_id)
            except Exception:  # noqa: BLE001 - the chat stays retired; what a listener couldn't do is logged
                log.exception("storm chats: a listener of retired chat %s failed", chat_id)
        return chat_id

    @staticmethod
    def folder(chat: Mapping[str, Any]) -> Path:
        """Where the chat's coordinator works: the projects root, or the project folder."""
        return attachments.chat_folder(chat)

    # ── the sessions that speak for a chat ───────────────────────────────

    async def with_coordinator(self, chat: Mapping[str, Any], fn: Callable[[Writes, str], T]) -> T:
        """Run ``fn(w, coordinator session)`` in one transaction, starting the
        chat's coordinator in that same transaction when it has none
        (incarnation 1, ch 11 §6.1) or when the live one is due to be
        replaced and between inputs (its successor, ``recycle``). When the
        successor can't start or the live one took an input meanwhile, the
        live one gets it. One chat's coordinators start one at a time."""
        async with self._lock(chat["id"]):
            # Read now: a chat retired since the caller read it starts nothing (§0.102).
            self.writable(await self.chat(chat["id"]))
            live = await self.engine.store.read(lambda conn: live_coordinator(conn, chat["id"]))
            if live is None:
                return await self._start_coordinator(chat, fn, predecessor=None, why=None)
            due = await self._due(chat, live)
            if due is not None:
                done = await self._recycle(chat, fn, live, due)
                if done:
                    return done[0]
            return await self.engine.write(lambda w: fn(w, live))

    async def recycle_if_due(self, chat: Mapping[str, Any]) -> str | None:
        """Replace the chat's coordinator now if it is due and between inputs;
        returns why. Its successor starts with its next real wake."""
        async with self._lock(chat["id"]):
            live = await self.engine.store.read(lambda conn: live_coordinator(conn, chat["id"]))
            due = await self._due(chat, live) if live is not None else None
            if due is not None and await self._recycle(chat, lambda w, session_id: None, live, due):
                return due
            return None

    async def _recycle(self, chat: Mapping[str, Any], fn: Callable[[Writes, str], T], live: str,
                       why: str) -> list[T]:
        """Replace ``live`` by its successor, with ``fn`` in that transaction;
        ``[fn's result]``, or ``[]`` when it stays (said in the log): also
        while the founder holds the chat, where no session starts."""
        try:
            built = await self._coordinator(chat)
        except ChatRefused as exc:
            log.warning("storm chats: %s's coordinator stays, its successor can't start (%s): %s", chat["id"],
                        exc.code, exc.message)
            return []
        try:
            return [await self._start_coordinator(chat, fn, predecessor=live, why=why, built=built)]
        except recycle.Busy:
            log.info("storm chats: %s's coordinator took an input; it is replaced at its next boundary", chat["id"])
            return []
        except IntentRefused as exc:
            log.info("storm chats: %s's coordinator stays while the founder holds it: %s", chat["id"], exc.message)
            return []

    async def _coordinator(self, chat: Mapping[str, Any]) -> tuple[str, str, Any]:
        """The chat's coordinator as its preset builds it now: the agent (its
        runtime logged in), the role and the preset's result."""
        pin = await self._pin("chat", chat["id"])
        role, _preset = COORDINATOR[chat["kind"]]
        agent, runtime = await self.runtime_for(pin.get("agent"), f"run this chat's {role}")
        intelligence = await self._pinned(agent, pin) or Intelligence(pin.get("model"), pin.get("effort"))
        return agent, role, self._preset(chat, agent, runtime, intelligence)

    async def _pinned(self, agent: str, pin: Mapping[str, Any]) -> Intelligence | None:
        """The chat's pin as its coordinator runs it, by the catalog's answer
        for the pinned model (read bounded, ``catalog``): the CLI's own-choice
        row is no override, and one that takes no effort runs with none. None
        when that answer is needed but can't be read now."""
        if not pin.get("model") and pin.get("effort"):
            return Intelligence(None, pin["effort"])
        try:
            catalog = await self.catalog(agent, "run this chat's coordinator", bounded=True)
        except ServiceError as exc:
            log.warning("storm chats: %s's catalog can't be read (%s): %s", agent, exc.code, exc.message)
            return None if pin.get("model") else Intelligence()
        return Intelligence(*catalog.running(pin.get("model"), pin.get("effort"))).informed(catalog)

    def _preset(self, chat: Mapping[str, Any], agent: str, runtime: c.Runtime, intelligence: Intelligence) -> Any:
        role, preset = COORDINATOR[chat["kind"]]
        return presets.build(PresetContext(preset=preset, agent=agent, cwd=str(self.folder(chat)),
                                           project=chat.get("project"), intelligence=intelligence,
                                           comms=server_for(role)), runtime.features())

    async def _due(self, chat: Mapping[str, Any], session_id: str) -> str | None:
        """Why the live coordinator should be replaced now (``recycle.reason``),
        or None; never while it is busy (a turn, a held call, a sub-agent),
        its input hasn't ended, or it is paused. Reads the store and the
        runtime's feature list, and for a pinned model the catalog (bounded;
        when it can't be read now, the prompt and settings aren't judged
        changed)."""
        session = await self.engine.get_session(session_id)
        if session["state"] not in recycle.BETWEEN_INPUTS or session["paused"]:
            return None             # a paused one waits for the person (the loop breaker), with its wakes
        pin = await self._pin("chat", chat["id"])
        agent_changed = bool(pin.get("agent")) and pin["agent"] != session["agent"]
        runtime = self.engine.runtime(session["agent"])
        changed = False
        intelligence = await self._pinned(session["agent"], pin) if runtime is not None else None
        if intelligence is not None:
            stored = await self.engine.store.read(lambda conn: conn.execute(
                "SELECT spec FROM sessions WHERE id = ?", (session_id,)).fetchone()[0])
            fresh = self._preset(chat, session["agent"], runtime, intelligence)
            changed = fresh.fingerprint != presets.fingerprint(spec_from_json(stored))
        features = runtime.features() if runtime is not None else None

        def why(conn) -> str | None:
            if not recycle.input_ended(conn, session_id):
                return None
            return recycle.reason(conn, session_id, features=features, fingerprint_changed=changed,
                                  agent_changed=agent_changed)
        return await self.engine.store.read(why)

    async def _start_coordinator(self, chat: Mapping[str, Any], fn: Callable[[Writes, str], T], *,
                                 predecessor: str | None, why: str | None,
                                 built: tuple[str, str, Any] | None = None) -> T:
        """Create the chat's coordinator with ``fn`` in its transaction; with
        a ``predecessor``, retire that one in it too, saying ``why``, only
        while it is between inputs (else ``recycle.Busy``, nothing
        written)."""
        agent, role, result = built or await self._coordinator(chat)
        _role, preset = COORDINATOR[chat["kind"]]
        out: list[T] = []

        def create(w: Writes, session_id: str) -> None:
            if predecessor is not None:
                recycle.succeed(w, old=predecessor, new=session_id, why=why, chat=chat)
            out.append(fn(w, session_id))

        async def make() -> None:
            await self.engine.create_session(result.spec, agent=agent, role=role, preset=preset,
                                             chat_id=chat["id"], requires=result.requires, also=create)
        if predecessor is None:
            await make()
            return out[0]
        async with self.engine.between_inputs(predecessor) as idle:
            if not idle:
                raise recycle.Busy(predecessor)
            await make()
        log.info("storm chats: coordinator %s of %s retired (%s)", predecessor, chat["id"], why)
        self.engine.retired(predecessor)
        return out[0]

    async def start_thread(self, chat: Mapping[str, Any], ts: str, title: str, chosen: Intelligence,
                           also: Callable[[Writes, str, str | None], T], *, refuse_wrong: bool = False,
                           unchosen: str | None = None, agent: str | None = None, preset: str = "thread",
                           root: Callable[[Writes], None] | None = None, chosen_by: str = "router",
                           persona: personas.Persona | None = None, permissions: str | None = None) -> T:
        """A thread rooted on the timeline message ``ts`` and its session, in
        one transaction with ``also(w, thread session, note)`` (ch 11 §7.1).
        Its folder is its worktree, or the project folder when the project
        isn't a git repository, said on the thread (ch 13 §2.4). The model
        and effort the router ``chosen`` for it are checked against its
        agent's catalog and kept as the thread's own until the person pins
        another (ch 11 §3.3); never its chat's pin (§0.103). A choice the
        catalog lacks, or one that can't be checked now, is not used: the
        thread runs on its preset's default, and ``note`` (also said on the
        thread) is why (§0.105). ``refuse_wrong`` and ``unchosen`` are
        ``routed_intelligence``'s.

        A job's run (ch 10 §4.5) names its ``agent`` (else the active one),
        runs on the ``job`` preset, writes its root message ``ts`` with
        ``root`` first in the same transaction, and its model and effort were
        ``chosen_by`` the job.

        A run with an agent (``persona``) works as it: its runtime,
        model and effort are the defaults ``agent`` and ``chosen`` override,
        and its root message keeps ``extra.persona`` in the same transaction
        (continuation copies it).

        ``permissions`` is the thread's own permission mode (a continuation
        keeps it); without it the thread follows the project's. The mode is
        checked again inside the creating transaction: if it changed after
        the spec was built, nothing is written and the start is built again,
        up to ``PERMISSION_RETRIES`` times."""
        if persona is not None:
            agent = agent or persona.runtime
            chosen = Intelligence(chosen.model or persona.model, chosen.effort or persona.effort, chosen.takes_effort)
        where = await asyncio.to_thread(place, self.folder(chat), ts)
        agent, runtime, runtime_note = await self.choose_runtime(chat, agent, THREAD_PURPOSE)
        intelligence, note = await routed_intelligence(runtime, chosen, refuse_wrong=refuse_wrong, unchosen=unchosen,
                                                     catalogs=self.engine.catalogs)
        intelligence = await self._informed(agent, intelligence)

        def effective(conn) -> str:
            return permissions or chat_permissions(conn, chat["id"]) or DEFAULT_SETTING
        for _attempt in range(1 + PERMISSION_RETRIES):
            setting = await self.engine.store.read(effective)
            try:
                return await self._create_thread(chat, ts, title, also, agent=agent, runtime=runtime, where=where,
                                                 preset=preset, intelligence=intelligence, note=note,
                                                 runtime_note=runtime_note, root=root, chosen_by=chosen_by,
                                                 persona=persona, permissions=permissions, setting=setting,
                                                 effective=effective)
            except _SettingMoved:
                continue
        raise ChatRefused("permissions_changed", "The project's permission mode kept changing while this thread "
                                                 "started, so it wasn't started. Start it again.", status=409)

    async def _create_thread(self, chat: Mapping[str, Any], ts: str, title: str,
                             also: Callable[[Writes, str, str | None], T], *, agent: str, runtime: c.Runtime,
                             where: Any, preset: str, intelligence: Intelligence, note: str | None,
                             runtime_note: str | None, root: Callable[[Writes], None] | None, chosen_by: str,
                             persona: personas.Persona | None, permissions: str | None, setting: str,
                             effective: Callable[[Any], str]) -> T:
        """``start_thread``'s session and rows, built for the permission mode
        ``setting``; ``_SettingMoved`` (all rolled back) when the saved mode
        is no longer that one when the transaction runs."""
        result = presets.build(PresetContext(preset=preset, agent=agent, cwd=where.cwd, project=chat["project"],
                                             intelligence=intelligence, comms=server_for("thread"),
                                             persona=persona, permissions=setting),
                               runtime.features())
        out: list[T] = []

        def create(w: Writes, session_id: str) -> None:
            if effective(w) != setting:
                raise _SettingMoved()
            if root is not None:
                root(w)
            if persona is not None:
                w.execute("UPDATE messages SET extra = json_set(extra, '$.persona', json(?)) WHERE id = ?",
                          (json.dumps(persona_record(persona)), ts))
            if rows.get_thread(w, chat["id"], ts) is not None:
                raise ChatRefused("thread_exists", "That message already has a thread; send it a follow-up "
                                                   "instead.", status=409)
            rows.add_thread(w, chat_id=chat["id"], ts=ts, title=title, session_id=session_id, cwd=where.cwd)
            for said in (where.note, runtime_note, note):
                if said:
                    rows.add_message(w, chat_id=chat["id"], thread_ts=ts, author_kind="system", author_id="xo",
                                     text=said)
            pinned = bool(intelligence.model or intelligence.effort)
            if pinned or permissions:
                # A row holding only the thread's own mode pins no agent, model or effort.
                w.execute("INSERT INTO intelligence (scope, scope_id, agent, model, effort, permissions, set_by, "
                          "set_at) VALUES ('thread', ?, ?, ?, ?, ?, ?, ?)",
                          (thread_scope(chat["id"], ts), agent if pinned else None, intelligence.model,
                           intelligence.effort, permissions, chosen_by, w.now))
            out.append(also(w, session_id, note))
        await self.engine.create_session(result.spec, agent=agent, role=result.role, preset=preset,
                                         chat_id=chat["id"], thread_ts=ts, requires=result.requires, also=create)
        return out[0]

    async def thread_agents(self, chat: Mapping[str, Any] | None) -> list[str]:
        """The runtimes a coordinator may start ``chat``'s next thread on, read
        without any catalog: the one a thread runs on when none is named
        first, then every other one the project allows that is signed in, as
        the space advisory knows them (a thread's start checks its runtime
        live). A usage limit doesn't remove one."""
        policy = await self.runtime_policy(chat)
        advisory = self.engine.advisory
        facts = await advisory.read_runtimes(runtime_health.CHECK_WAIT_S)
        health = [runtime_health.known(f, self.engine.pool, advisory=advisory) for _, f in sorted(facts.items())]
        try:
            first = runtime_policy.choose(policy, health, wanted=None, server_default=default_runtime()).agent
        except runtime_policy.NoRuntime:
            first = None
        reachable = (h.agent for h in health if h.installed and h.logged_in and policy.permits(h.agent))
        return list(dict.fromkeys(a for a in [first, *reachable] if a is not None))

    async def _informed(self, agent: str, intelligence: Intelligence) -> Intelligence:
        """``intelligence`` with its model's efforts from the kept catalog; as given when that can't be read."""
        try:
            return intelligence.informed(await self.catalog(agent, THREAD_PURPOSE, bounded=True))
        except ServiceError as exc:
            log.warning("storm chats: %s's catalog can't be read (%s): %s", agent, exc.code, exc.message)
            return intelligence

    async def thread_catalog(self, *, bounded: bool = False) -> Catalog:
        """The catalog a new thread's model and effort are chosen from: that
        of the agent ``start_thread`` runs it on (ch 10 §3.2)."""
        return await self.catalog(default_runtime(), THREAD_PURPOSE, bounded=bounded)

    async def catalog(self, agent: str, purpose: str, *, bounded: bool = False) -> Catalog:
        """``agent``'s catalog; ``ChatRefused`` when it has no runtime or its
        models can't be read now. ``bounded`` waits at most
        ``CATALOG_WAIT_S`` (then ``catalog_slow``): the read is one task per
        agent the chats own, shared by such callers, so a waiter that gives
        up never cancels a slow models probe and the next caller gets its
        answer."""
        runtime = self._runtime(agent, purpose)
        if not bounded:
            return await read_catalog(runtime, self.engine.catalogs)
        read = self._catalog_reads.get(agent)
        if read is None or read.done():
            read = self.spawn(self._catalog_outcome(runtime, self.engine.catalogs), f"catalog:{agent}")
            if read is None:
                raise EngineUnavailable("engine_not_running", "Storm's chats have stopped; retry shortly.")
            self._catalog_reads[agent] = read
        try:
            outcome = await asyncio.wait_for(asyncio.shield(read), CATALOG_WAIT_S)
        except TimeoutError:
            raise ChatRefused("catalog_slow", f"{agent}'s models weren't read within {CATALOG_WAIT_S:g} s",
                              status=503) from None
        if isinstance(outcome, ChatRefused):
            raise outcome
        return outcome

    def warm_catalogs(self) -> asyncio.Task | None:
        """Read every allowed, signed-in runtime's catalog in the background (at start), one runtime at a time;
        a bounded read meanwhile gets the runtime's saved list at once, if it saved one. Failures are logged."""
        return self.spawn(self._warm_catalogs(), "catalog-warm")

    async def _warm_catalogs(self) -> None:
        policy = await self.runtime_policy(None)
        for agent in runtime_providers():       # one at a time: a boot doesn't start every CLI at once
            if policy.permits(agent) and self.engine.runtime(agent) is not None:
                try:
                    await self._warm_catalog(agent)
                except Exception:               # one CLI's surprise doesn't stop the others' warm
                    log.exception("storm chats: %s's catalog warm failed", agent)

    async def _warm_catalog(self, agent: str) -> None:
        purpose = "read its models"
        try:
            runtime = self._runtime(agent, purpose)
            info = await runtime.describe()
            if info.cli_path and info.logged_in:
                await read_catalog(runtime, self.engine.catalogs)     # unbounded: the next runtime waits for it
        except ChatRefused as exc:
            log.info("storm chats: %s's catalog wasn't warmed (%s): %s", agent, exc.code, exc.message)
        except (ServiceError, c.RuntimeFailure) as exc:
            log.info("storm chats: %s's catalog wasn't warmed: %s", agent, exc)

    @staticmethod
    async def _catalog_outcome(runtime: c.Runtime, catalogs: Catalogs) -> Catalog | ChatRefused:
        """The catalog, or why not, as a value: a shared read whose waiters
        all gave up still ends without an unretrieved error."""
        try:
            return await read_catalog(runtime, catalogs)
        except ChatRefused as exc:
            return exc

    async def _pin(self, scope: str, scope_id: str) -> dict[str, Any]:
        row = await self.engine.store.read(lambda conn: conn.execute(
            "SELECT agent, model, effort FROM intelligence WHERE scope = ? AND scope_id = ?",
            (scope, scope_id)).fetchone())
        return dict(zip(("agent", "model", "effort"), row)) if row else {}

    async def runtime_policy(self, chat: Mapping[str, Any] | None) -> runtime_policy.Policy:
        """The Space's runtime policy with ``chat``'s project override over it."""
        def read(conn) -> runtime_policy.Policy:
            space = chat_router.read_setting(conn, runtime_policy.SPACE_KEY, {})
            project = chat_router.read_setting(conn, runtime_policy.project_key(chat["id"]), {}) if chat else {}
            return runtime_policy.effective(space, project)
        return await self.engine.store.read(read)

    async def runtime_health(self) -> list[runtime_health.Health]:
        """Every runtime's health now (``storm.health``), read together."""
        return await runtime_health.check_all(runtime_providers(), self.engine.runtime, self.engine.pool)

    async def choose_runtime(self, chat: Mapping[str, Any], wanted: str | None,
                             purpose: str) -> tuple[str, c.Runtime, str | None]:
        """The runtime a new thread runs on (``runtime_policy.choose``), and
        the sentence said on the thread when it isn't the one asked for or
        must wait. Refuses (409) when none can take the work."""
        choice = runtime_policy.choose(await self.runtime_policy(chat), await self.runtime_health(),
                                       wanted=wanted and resolve_runtime(wanted), server_default=default_runtime())
        if choice.fell_back_from:
            log.info("storm chats: %s's new thread runs on %s, not %s", chat["id"], choice.agent,
                     choice.fell_back_from)
        return choice.agent, self._runtime(choice.agent, purpose), choice.note

    async def runtime_for(self, pinned: str | None, purpose: str) -> tuple[str, c.Runtime]:
        """The agent a new session runs on (ch 10 §3.2) and its runtime; it
        must have one and be logged in."""
        agent = pinned or default_runtime()
        runtime = self._runtime(agent, purpose)
        try:
            info = await runtime.describe()
        except c.RuntimeFailure as exc:
            raise ChatRefused(exc.code, f"{agent} can't {purpose} now: {exc.message}", status=409) from exc
        if not info.logged_in:
            raise ChatRefused("auth_required", f"{agent} can't {purpose}: it isn't logged in. Connect it, then try "
                                               "again.", status=409)
        return agent, runtime

    async def persona(self, chat: Mapping[str, Any], name: str, level: str | None = None) -> personas.Persona:
        """The agent ``name`` as ``chat``'s project sees it (``level`` None:
        the one that wins); refuses one that is gone or has mistakes, so a
        run never works as half an agent."""
        found = await asyncio.to_thread(personas.resolve, chat.get("project"), name, level)
        if found is None:
            raise ChatRefused("no_such_persona", f"There is no agent {name!r} in this project or the Space; "
                                                 "list_personas shows them.", status=404)
        if found.problems:
            raise ChatRefused("persona_has_problems", f"The agent {name!r} ({found.path}) has mistakes to fix "
                                                      f"first: {'; '.join(p.message for p in found.problems)}",
                              status=409)
        return found

    def _runtime(self, agent: str, purpose: str) -> c.Runtime:
        runtime = self.engine.runtime(agent)
        if runtime is None:
            raise ChatRefused("no_runtime", f"{agent} can't {purpose}: it has no storm runtime. Pin an agent that "
                                            "has one.", status=409)
        return runtime

    def _lock(self, chat_id: str) -> asyncio.Lock:
        return self._locks.setdefault(chat_id, asyncio.Lock())

    def memory_lock(self, chat_id: str) -> asyncio.Lock:
        """One memory write per chat at a time: the file and its stored
        version move together."""
        return self._memory_locks.setdefault(chat_id, asyncio.Lock())

    def permissions_lock(self, chat_id: str) -> asyncio.Lock:
        """One permission mode change per chat at a time, from its write
        until every thread it covers has the saved mode."""
        return self._permissions_locks.setdefault(chat_id, asyncio.Lock())


def thread_scope(chat_id: str, ts: str) -> str:
    """A thread's id among the ``intelligence`` scopes."""
    return f"{chat_id}:{ts}"


def boot(engine: Engine, queue: Any) -> Chats:
    """Start the conversation on a running engine and its review queue: it
    hears the engine's commits (``lifecycle``) and the queue's decisions
    (``conversation``), judges the inputs that ended while it wasn't running
    (``Lifecycle.recover``), and hands a routing a restart cut short to its
    coordinator (``delivery.recover``)."""
    from services.cowork_agent.storm.chats import delivery
    from services.cowork_agent.storm.chats.lifecycle import Lifecycle
    global _chats
    _chats = Chats(engine, queue)
    if queue.conversation is not None:
        queue.conversation.chats = _chats
    project_management.on_removed(_project_removed)
    lifecycle = Lifecycle(_chats)
    engine.subscribe(lifecycle)
    from services.cowork_agent.storm.chats.thread_status import Publisher
    engine.subscribe(Publisher(_chats))
    from services.cowork_agent.storm.chats.authority import Reporter
    authority = Reporter(_chats)
    engine.subscribe(authority)
    _chats.spawn(authority.recover(), "recover-authority")
    from services.cowork_agent.storm.chats.limits import LimitCards
    engine.subscribe(LimitCards(_chats))
    _chats.spawn(lifecycle.recover(), "recover-inputs")
    _chats.spawn(delivery.recover(_chats), "recover-routing")
    _chats.start_sweep()
    from services.cowork_agent.storm.chats.keeper import GoalKeeper
    _chats.keeper = GoalKeeper(_chats)
    _chats.keeper.start()
    from services.cowork_agent.storm.notices import MemoryNotices, RuntimeChanges
    _chats.notices = MemoryNotices(_chats)
    _chats.notices.start()
    _chats.runtime_changes = RuntimeChanges(_chats)
    _chats.runtime_changes.start()
    return _chats


async def _project_removed(name: str, pid: str | None) -> None:
    """A project removed through XO retires its chat (§0.102); with no
    conversation running there is nothing live to retire now."""
    if _chats is not None:
        await _chats.retire_project(name, pid)


async def shutdown() -> None:
    global _chats
    chats, _chats = _chats, None
    if chats is not None:
        await chats.stop()


def current() -> Chats:
    if _chats is None:
        raise EngineUnavailable("engine_not_running", "Storm's chats aren't running in this server (they start with "
                                                      "the engine); retry shortly.")
    return _chats
