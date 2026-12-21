"""One agy session over the Agent Client Protocol: ``agy acp``, one
long-lived process per session, JSON-RPC over its stdio (agy 1.5.15+).

The same session as ``AgySession`` in everything XO decides: XO's plugin
hook still answers every tool call of the session and of its sub-agents
(``on_hook``), adds the role's prompt and the turn's hidden context, and the
MCP relay still carries XO's servers. ACP is the transport, and it gives
XO what stream-json can't:

* turns: each message is one ``session/prompt`` request, and its answer is
  the turn's end (``stopReason``, the turn's usage with its sub-agents' and
  background work's), so no turn is matched to a send by order;
* tool calls by agy's own id (the id XO's hook sees), with their diffs and
  output; the model's thinking as it streams; agy's plan;
* interrupt is ``session/cancel``; model and effort (agy's ``thought_level``)
  change with ``session/set_*``. The permission mode is set when launching
  or loading the session;
* agy's own permission asks arrive as ``session/request_permission`` and are
  decided by XO like any other ask.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
from collections import deque
from dataclasses import replace
from functools import partial
from typing import Any, Callable, Mapping

from services.cowork_agent.adapters.antigravity.runtime import argv as a
from services.cowork_agent.adapters.antigravity.runtime.account import is_quota
from services.cowork_agent.adapters.antigravity.runtime.acp_wire import AcpWire
from services.cowork_agent.adapters.antigravity.runtime.env import session_env
from services.cowork_agent.adapters.antigravity.runtime.install import agy_server_name
from services.cowork_agent.adapters.antigravity.runtime.session import (
    CONTEXTS_KEPT,
    KILL_GRACE_S,
    NOT_STARTED,
    START_TIMEOUT_S,
    AgySession,
)
from services.cowork_agent.adapters.antigravity.runtime.tools import describe

#: Why a turn carries on past agy's stop: a message sent mid-turn came after its last model call.
STEER_REASON = "A new message was sent to you while you worked; it follows. Read it and act on it."
#: Heads a message sent mid-turn that agy's process ended before reading; it goes with the next one.
UNREAD = "[Sent to you during your last turn, which ended before you could read it:]"
from services.cowork_agent.adapters.antigravity.runtime.wire import Out
from services.cowork_agent.adapters.contract import (
    Effort,
    Notice,
    ProcessHandle,
    RateLimit,
    RunStarted,
    RuntimeFailure,
    SupportItem,
    SupportReport,
    TurnFinished,
    UserInput,
)

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
CLIENT_INFO = {"name": "xo_space", "title": "XO Space", "version": "1"}     # as codex's; never another client's name
#: agy's native ACP mode IDs. Skip uses the default ID with a launch flag.
AGY_PLAN, AGY_AUTO, AGY_DEFAULT = "plan", "auto", "default"
#: JSON-RPC: the method isn't served; agy's "not found" for an unknown session.
METHOD_NOT_FOUND = -32601
NOT_FOUND_CODES = (-32002, -32004)
class AcpError(Exception):
    """A JSON-RPC error agy answered with."""

    def __init__(self, code: object, message: str) -> None:
        super().__init__(message)
        self.code = code if isinstance(code, int) else None
        self.message = message


#: How long a starting session waits for agy's own report of the mode it was
#: set to (``current_mode_update`` may follow ``session/set_mode``'s reply).
MODE_CONFIRM_S = 10.0


class AcpSession(AgySession):
    """``contract.Session`` on ``agy acp``."""

    def __init__(self, *, on_levels: Callable[[tuple[str, ...]], None] | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self._on_levels = on_levels                      # told agy's thought levels, lowest first, as agy lists them
        spec = self._spec
        self._wire = AcpWire(cwd=spec.cwd, runs_detail=spec.runs_detail, thinking=spec.thinking != "off",
                             servers=tuple(agy_server_name(m.name) for m in spec.mcp_servers))
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._requests: set[asyncio.Task] = set()       # agy's own requests being answered
        self._prompts: deque[tuple[str, str]] = deque()  # (turn id, text) not yet sent to agy
        #: (origin, text) sent mid-turn, waiting for agy's next model call to join the running turn
        self._steers: list[tuple[str, str]] = []
        self._prompter: asyncio.Task | None = None
        self._loading = False                            # session/load is replaying the conversation
        self._settings_lock = asyncio.Lock()
        self._agy: dict[str, str | None] = {"mode": None, "model": None, "effort": None}
        self._synced_mode: str | None = None
        self._mode_noted = asyncio.Event()               # agy reported a mode (``current_mode_update``)
        self._level: str | None = None                   # the thought level agy runs
        self._levels: tuple[str, ...] | None = None      # the thought levels agy offers for its model
        self._level_refused: list[SupportItem] = []             # efforts agy's levels don't include, for update()'s report

    # ── start ────────────────────────────────────────────────────────────

    async def _attach(self) -> None:
        await super()._attach()
        self._thinking_tail = None                       # ACP streams the thinking itself

    async def _launch(self, resume: str | None) -> None:
        """``agy acp`` on the conversation (``resume``: ``session/load``,
        else ``session/new``), with the session's model, effort and mode."""
        spec = self._spec
        if self._prepare is not None:
            await self._prepare()
        env = await asyncio.to_thread(session_env, spec_env=spec.env, socket=self._server.path if self._server
                                      else None, label=f"agy session {self.id}",
                                      coordinator=spec.orchestration == "coordinator")
        self._planned = None
        self._sent_in_process = 0
        self._agy = {"mode": None, "model": None, "effort": None}
        self._synced_mode = None
        try:
            handle = await self._host.launcher.spawn(a.acp_argv(self._binary, spec), cwd=spec.cwd, env=env,
                                                     label=f"storm agy {self.id}")
        except OSError as exc:
            if not await asyncio.to_thread(os.path.isdir, spec.cwd):
                raise self._missing_cwd() from None
            raise RuntimeFailure("cli_missing", f"the agy CLI can't be started ({self._binary}: "
                                                f"{exc.strerror or exc}); install it, or point AGY_CLI_PATH at an "
                                                "executable agy") from exc
        self._handle = handle
        self._process_done = asyncio.Event()
        self._stderr.clear()
        self._relays_up.clear()
        self._reader = asyncio.create_task(self._read(handle), name=f"agy-reader:{self.id}")
        self._stderr_task = asyncio.create_task(self._read_stderr(handle), name=f"agy-stderr:{self.id}")
        try:
            self._check_open()
            init = await self._start_call("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": CLIENT_INFO})
            if not isinstance(init, Mapping) or init.get("protocolVersion") != PROTOCOL_VERSION:
                raise RuntimeFailure("cli_too_old", "agy doesn't speak ACP version 1; update agy (`agy update`)")
            if resume:
                self._loading = True
                try:
                    opened = await self._start_call("session/load", {"sessionId": resume, "cwd": spec.cwd,
                                                                     "mcpServers": []})
                except AcpError as exc:
                    if exc.code in NOT_FOUND_CODES or "not found" in exc.message.lower():
                        raise RuntimeFailure("session_not_found", f"agy has no conversation {resume}; XO can "
                                                                  "replace it only if no input was ever submitted"
                                             ) from exc
                    raise
                finally:
                    self._loading = False
                conversation = resume
            else:
                opened = await self._start_call("session/new", {"cwd": spec.cwd, "mcpServers": []})
                conversation = opened.get("sessionId") if isinstance(opened, Mapping) else None
                if not isinstance(conversation, str) or not conversation:
                    raise RuntimeFailure("protocol", "agy started without a session id" + self._stderr_tail())
            self._check_open()
            self.native_id = conversation
            self._wire.conversation = conversation
            self._read_state(opened if isinstance(opened, Mapping) else {})
            if not self.model and self._agy["model"]:
                self.model = self._agy["model"]
            await self._sync_settings()
            await self._say_refused()
            await self._confirm_mode()
        except AcpError as exc:
            await self._abandon(handle)
            raise RuntimeFailure("protocol", f"agy refused to start the session: {exc.message}"
                                 + self._stderr_tail()) from exc
        except BaseException:
            await self._abandon(handle)
            raise

    def _check_open(self) -> None:
        if self._closing is not None or self._finished.is_set():
            raise RuntimeFailure("process_died", f"session {self.id} was closed while agy started")

    async def _start_call(self, method: str, params: Mapping[str, Any]) -> Any:
        try:
            return await self._call(method, params, timeout=START_TIMEOUT_S)
        except asyncio.TimeoutError as exc:
            raise RuntimeFailure("timeout", f"agy didn't answer {method} within {START_TIMEOUT_S:g} s"
                                 + self._stderr_tail(), retryable=True) from exc

    async def _abandon(self, handle: ProcessHandle) -> None:
        self._planned = "start_failed"
        await handle.terminate(KILL_GRACE_S)
        await self._await_reader()

    def _read_state(self, opened: Mapping[str, Any]) -> None:
        """agy's mode, model and thought levels, from ``session/new`` or
        ``session/load``."""
        modes = opened.get("modes") if isinstance(opened.get("modes"), Mapping) else {}
        if isinstance(modes.get("currentModeId"), str):
            self._agy["mode"] = modes["currentModeId"]
        models = opened.get("models") if isinstance(opened.get("models"), Mapping) else {}
        if isinstance(models.get("currentModelId"), str):
            self._agy["model"] = models["currentModelId"]
        self._read_options(opened.get("configOptions"))

    def _read_options(self, options: object) -> None:
        for option in options if isinstance(options, list) else ():
            if isinstance(option, Mapping) and option.get("id") == "model" and isinstance(option.get("currentValue"), str):
                self._agy["model"] = option["currentValue"]
        for option in options if isinstance(options, list) else ():
            if isinstance(option, Mapping) and option.get("id") == "thought_level":
                values = option.get("options") if isinstance(option.get("options"), list) else []
                self._level = option["currentValue"] if isinstance(option.get("currentValue"), str) else None
                self._levels = tuple(str(v.get("value")) for v in values if isinstance(v, Mapping))
                if self._levels and self._on_levels is not None:
                    self._on_levels(self._levels)
                return
        if isinstance(options, list):
            self._levels, self._level = (), None         # this model takes no thought level

    def running(self) -> tuple[str | None, str | None]:
        return self._agy["model"], self._level

    # ── JSON-RPC ─────────────────────────────────────────────────────────

    async def _send_line(self, message: Mapping[str, Any]) -> None:
        await self._write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

    async def _call(self, method: str, params: Mapping[str, Any], *, timeout: float | None = None) -> Any:
        rid = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            await self._send_line({"id": rid, "method": method, "params": dict(params)})
            if timeout is None:
                return await future
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        finally:
            self._pending.pop(rid, None)

    async def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        await self._send_line({"method": method, "params": dict(params)})

    async def _respond(self, rid: object, *, result: Any = None, error: Mapping[str, Any] | None = None) -> None:
        body: dict[str, Any] = {"id": rid}
        if error is not None:
            body["error"] = dict(error)
        else:
            body["result"] = result
        with contextlib.suppress(RuntimeFailure):
            await self._send_line(body)

    async def _dispatch(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            await self._deliver(self._wire.unknown("a line that is not JSON"))
            return
        if not isinstance(msg, dict):
            await self._deliver(self._wire.unknown("a line that is not a JSON object"))
            return
        method = msg.get("method")
        if method is None:
            future = self._pending.get(msg.get("id")) if isinstance(msg.get("id"), int) else None
            if future is None or future.done():
                return
            error = msg.get("error")
            if isinstance(error, Mapping):
                future.set_exception(AcpError(error.get("code"), str(error.get("message") or "error")))
            else:
                future.set_result(msg.get("result"))
            return
        if "id" in msg:
            self._track(asyncio.ensure_future(self._agent_request(msg)))
            return
        if method != "session/update":
            await self._deliver(self._wire.unknown(f"notification {method!r}"))
            return
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
        update = params.get("update") if isinstance(params.get("update"), Mapping) else {}
        self._note_state(update)
        if self._loading or (self.native_id and params.get("sessionId") not in (None, self.native_id)):
            return                                       # a load's replay: history XO has already
        await self._deliver(self._wire.update(update), raw=msg)

    def _note_state(self, update: Mapping[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
            self._agy["mode"] = update["currentModeId"]
            self._mode_noted.set()
        elif kind == "config_option_update":
            self._read_options(update.get("configOptions"))

    def _track(self, task: asyncio.Task) -> None:
        self._requests.add(task)
        task.add_done_callback(self._requests.discard)

    # ── agy's requests ───────────────────────────────────────────────────

    async def _agent_request(self, msg: Mapping[str, Any]) -> None:
        rid, method = msg.get("id"), msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
        if method != "session/request_permission":
            await self._respond(rid, error={"code": METHOD_NOT_FOUND, "message": f"XO doesn't serve {method}"})
            return
        try:
            outcome = await self._permission(rid, params)
        except asyncio.CancelledError:
            await asyncio.shield(self._respond(rid, result={"outcome": {"outcome": "cancelled"}}))
            raise
        except Exception:  # noqa: BLE001 - a bug here refuses the action, never allows it
            log.exception("agy session %s: answering agy's permission request failed", self.id)
            outcome = _choose(params.get("options"), allow=False)
        await self._respond(rid, result={"outcome": outcome})

    async def _permission(self, rid: object, params: Mapping[str, Any]) -> dict[str, Any]:
        """agy asks before an action (its Auto mode wouldn't decide it): XO
        decides it like any other ask, recorded the same way."""
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), Mapping) else {}
        call_id = tool_call.get("toolCallId") if isinstance(tool_call.get("toolCallId"), str) else f"acp-{rid}"
        name = str(tool_call.get("name") or "tool")
        args = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), Mapping) else \
            tool_call.get("args") if isinstance(tool_call.get("args"), Mapping) else {}
        call = await asyncio.to_thread(partial(describe, servers=self._wire.servers), name, args, self._spec.cwd)
        answer = await self._ask(call_id, None, call, args)
        return _choose(params.get("options"), allow=answer.get("decision") in ("auto_approve", "allow"))

    # ── XO's hook ────────────────────────────────────────────────────────

    def _hook_call_id(self, payload: Mapping[str, Any], call_obj: Mapping[str, Any], conv: str) -> str:
        """agy's own tool call id, as ACP names the call; a sub-agent's calls
        keep the transcript's ``<conversation>:<step>``."""
        if self._root(payload) and isinstance(call_obj.get("id"), str) and call_obj["id"]:
            return call_obj["id"]
        return super()._hook_call_id(payload, call_obj, conv)

    def _agy_auto(self) -> bool:
        return self._mode == "auto" and not self._coordinator

    async def on_hook(self, event: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        conv = payload.get("conversationId")
        if isinstance(conv, str) and conv and not self._root(payload):
            await self._ensure_run(conv)
        if event == "Stop":
            if self._steers and self._root(payload) and payload.get("terminationReason") == "NO_TOOL_CALL" \
                    and payload.get("continuationActive") is not True:
                # a message came after agy's last model call: carry on, and PreInvocation hands it over
                return {"decision": "continue", "reason": STEER_REASON}
            # the prompt's answer ends a prompted turn; a turn agy started on its own ends with its loop
            if self._root(payload) and payload.get("fullyIdle") is True and self._prompter is None \
                    and self._wire.current is not None:
                await self._turn_done(self._wire.end_injected())
            return {}
        return await super().on_hook(event, payload)

    async def _ensure_run(self, conv: str) -> None:
        outs = self._wire.subagent_started(conv)
        if not outs:
            return
        await self._deliver(outs)
        for out in outs:
            if out.cls is RunStarted and out.fields["run"] not in self._followers:
                run = out.fields["run"]
                self._followers[run] = asyncio.create_task(self._follow(run), name=f"agy-run:{self.id}:{run}")

    # ── turns ────────────────────────────────────────────────────────────

    async def send(self, msg: UserInput) -> str:
        """Queue one message: agy runs it as soon as the turn before it
        ends (one ``session/prompt`` at a time)."""
        self._require_live()
        self._guard.check(self.model)
        async with self._send_lock:
            if await self._check_login():         # a fresh process takes this message (the engine recycles)
                raise RuntimeFailure("credentials_changed", "the agy login changed since this session started; "
                                     "it restarts before this message", retryable=True)
            await self._withdraw_plan(end_input=False)
            self._restart = False                        # settings change over ACP: nothing restarts
            if self._handle is not None and self._planned is not None:
                await self._process_done.wait()          # a stop is under way: the next process takes this
            if self._handle is None:
                await self._process_done.wait()
                await self._launch(self.native_id)
            text = msg.text
            if msg.images:
                text += "".join(f"\n\n[An image is attached at {path}. Read it with your file tool.]"
                                for path in msg.images)
            notes, self._notes = self._notes, []
            context = "\n\n".join([*notes, *([msg.context] if msg.context else [])]) or None
            if self._steerable():
                # It joins the running turn at agy's next model call (PreInvocation), as on claude.
                self._steers.append((msg.origin, "\n\n".join(p for p in (context, text) if p)))
                return self._wire.current_turn
            if context:
                if len(self._contexts) > CONTEXTS_KEPT:
                    self._contexts.clear()
                self._contexts.setdefault(text, deque()).append(context)
            turn_id = self._wire.expect_turn(msg.origin)
            self._input_open = True
            self._prompts.append((turn_id, text))
            if self._prompter is None or self._prompter.done():
                self._prompter = asyncio.create_task(self._prompt_loop(), name=f"agy-prompt:{self.id}")
            self._sent_in_process += 1
            if self._sent_in_process == 1:
                self._watch_comms()
            if self.state == "idle":
                self.state = "running"
            return turn_id

    async def _prompt_loop(self) -> None:
        try:
            while self._prompts and self._handle is not None and not self._ending:
                turn_id, text = self._prompts.popleft()
                try:
                    await self._sync_settings()
                    await self._say_refused()
                except (AcpError, asyncio.TimeoutError) as exc:
                    await self._deliver([Out(Notice, {"code": "settings_not_applied", "message":
                                                      f"agy didn't take the session's settings: {exc}"})])
                if turn_id not in self._wire.pending_turns():
                    continue                            # an interrupt ended it meanwhile
                if self._wire.current is not None:      # agy's own turn, still open: it ends here
                    await self._deliver(self._wire.end_injected())
                await self._deliver(self._wire.begin_turn())
                result, error = None, None
                try:
                    result = await self._call("session/prompt", {"sessionId": self.native_id,
                                                                 "prompt": [{"type": "text", "text": text}]})
                except AcpError as exc:
                    error = exc.message
                    if is_quota({"code": exc.code, "message": exc.message}):
                        await self._deliver([Out(RateLimit, {"status": "limited", "window": None})])
                except RuntimeFailure:
                    return                              # the process ended: its end closes the turn
                self._unsteered()
                await self._turn_done(self._wire.prompt_done(result if isinstance(result, Mapping) else None,
                                                             error))
        finally:
            if self._prompter is asyncio.current_task():
                self._prompter = None

    def _steerable(self) -> bool:
        """A turn XO prompted is running with nothing queued behind it, so a
        message sent now can join it."""
        return (self._handle is not None and not self._ending and self._planned is None
                and self._prompter is not None and not self._prompter.done()
                and self._wire.current is not None and not self._wire.pending and not self._prompts)

    def _pre_invocation(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Before each model call after the turn's first, the messages sent
        mid-turn join it as the person's (agy obeyed one so in the same turn,
        live 11-27)."""
        number = payload.get("invocationNum")
        if self._steers and self._root(payload) and isinstance(number, int) and number > 0:
            steps = [{"userMessage": text} for _, text in self._steers]
            self._steers.clear()
            return {"injectSteps": steps}
        return super()._pre_invocation(payload)

    def _unsteered(self) -> None:
        """Messages sent mid-turn that agy's turn ended before reading: each
        runs as the next turn, so none is lost."""
        for origin, text in self._steers:
            self._prompts.append((self._wire.expect_turn(origin), text))
        self._steers.clear()

    async def _turn_done(self, outs: list[Out]) -> None:
        """A turn's end: agy's answer means everything it started for the
        turn (sub-agents, background work) is done, unless more is queued."""
        if not self._prompts:
            outs = outs + [o for run in self._wire.live_runs() for o in self._wire.finish_run(run, "completed", None)]
        await self._deliver(outs)
        finished = next((o for o in reversed(outs) if o.cls is TurnFinished), None)
        if finished is None:
            return
        self._loop_idle = not self._prompts
        self._stop_seen = True
        await self._turn_ended(finished)

    async def interrupt(self, grace_s: float = 10) -> None:
        """``session/cancel``: agy ends the turn (its open tool calls closed,
        sub-agents and background work stopped) and stays up; messages not
        yet sent never start, and those sent into the turn that agy hadn't
        read go with the next message."""
        if self._finished.is_set() or self.state == "closing":
            return
        busy = self._wire.current is not None or self._prompts or self._wire.live_runs()
        if self._handle is None or not busy:
            await self._withdraw_plan(end_input=True)
            return
        self._prompts.clear()
        # Sent into the turn being stopped but not yet read: it reaches agy with the next message, as when
        # the process ends (``_process_ended``); the engine counts it as taken by this turn, so never dropped.
        self._notes.extend(f"{UNREAD}\n\n{text}" for _, text in self._steers)
        self._steers.clear()
        await self._deliver(self._wire.never_started(NOT_STARTED))
        for task in list(self._requests):
            task.cancel()
        with contextlib.suppress(RuntimeFailure):
            await self._notify("session/cancel", {"sessionId": self.native_id})
        prompter = self._prompter
        if prompter is not None and not prompter.done():
            done, _ = await asyncio.wait({prompter}, timeout=grace_s)
            if not done:
                await self._deliver([Out(Notice, {"code": "interrupt_escalated",
                                                  "message": f"agy did not stop within {grace_s:g} s; its process "
                                                             "group was terminated"})])
                await self._stop_process("interrupted", grace_s=0)
                return
        elif self._wire.current is not None:
            await self._deliver(self._wire.close_turn("interrupted", None))
        await self._deliver(self._wire.end_live_runs("stopped by an interrupt"))
        await self._idle_if_done(force=True)

    async def _stop_process(self, why: str, *, grace_s: float, sigint: bool = False) -> None:
        handle = self._handle
        if handle is None:
            return
        self._planned = why
        with contextlib.suppress(Exception):
            await handle.close_stdin()
        try:
            await asyncio.wait_for(self._process_done.wait(), grace_s or KILL_GRACE_S)
        except asyncio.TimeoutError:
            await handle.terminate(KILL_GRACE_S)
            await self._await_reader()

    async def _process_ended(self, handle: ProcessHandle, code: int | None, failure: Out | None) -> None:
        if handle is self._handle:
            gone = RuntimeFailure("process_died", f"agy exited (code {code})" + self._stderr_tail(), retryable=True)
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(gone)
            self._pending.clear()
            for task in list(self._requests):
                task.cancel()
            self._prompts.clear()
            # what was sent mid-turn reaches agy with the next message, never dropped with the process
            self._notes.extend(f"{UNREAD}\n\n{text}" for _, text in self._steers)
            self._steers.clear()
            self._agy = {"mode": None, "model": None, "effort": None}
        await super()._process_ended(handle, code, failure)

    async def _close(self, grace_s: float) -> None:
        for task in [*self._requests, *([self._prompter] if self._prompter else [])]:
            task.cancel()
        await super()._close(grace_s)

    # ── settings ─────────────────────────────────────────────────────────

    def _wanted_mode(self) -> str:
        if self._mode == "plan":
            return AGY_PLAN
        return AGY_AUTO if self._agy_auto() else AGY_DEFAULT

    async def _confirm_mode(self) -> None:
        """The session opens only once agy itself reports the wanted mode;
        else ``spec_refused``: it never runs in another one."""
        wanted = self._wanted_mode()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + MODE_CONFIRM_S
        while self._agy["mode"] != wanted:
            self._mode_noted.clear()
            left = deadline - loop.time()
            if left <= 0:
                raise RuntimeFailure("spec_refused", f"agy is in {self._agy['mode']}, the spec asked for {wanted}")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._mode_noted.wait(), left)

    async def _sync_settings(self) -> None:
        """agy's mode, model and thought level as the session's are now."""
        async with self._settings_lock:
            if self._handle is None or not self.native_id:
                return
            sid = self.native_id
            mode = self._wanted_mode()
            if self._synced_mode is None:
                self._synced_mode = self._agy["mode"]
            if mode != self._synced_mode:
                try:
                    await self._call("session/set_mode", {"sessionId": sid, "modeId": mode}, timeout=START_TIMEOUT_S)
                except AcpError as exc:
                    raise RuntimeFailure("spec_refused", f"agy is in {self._agy['mode']}, the spec asked for {mode}: "
                                         f"{exc.message}") from exc
                # The reply acknowledges the change. The current_mode_update may arrive later.
                self._synced_mode = mode
            model, effort = self.model, self._effort
            if model and model != self._agy["model"]:
                row = await self._row(model)            # a legacy per-level id: agy's base model at that level
                if row is not None and model != row.id and model in row.aliases:
                    model, effort = row.id, effort or row.aliases[model]
            if model and model != self._agy["model"]:
                changed = await self._call("session/set_config_option", {"sessionId": sid, "configId": "model",
                                                                          "value": model},
                                           timeout=START_TIMEOUT_S)
                self._agy["model"], self._agy["effort"] = model, None
                self._levels = None                     # the old model's levels say nothing of this one
                if isinstance(changed, Mapping) and changed.get("configOptions"):
                    self._read_options(changed["configOptions"])
                    self._agy["model"] = model
            if effort and effort != self._agy["effort"]:
                if self._levels is None or effort in self._levels:
                    await self._call("session/set_config_option", {"sessionId": sid, "configId": "thought_level",
                                                                    "value": effort}, timeout=START_TIMEOUT_S)
                    self._level = effort
                else:
                    offered = ", ".join(self._levels) or "none"
                    self._level_refused.append(SupportItem(
                        feature="update.effort", support="refused", mechanism="session/set_config_option thought_level",
                        enforced_by="none", note=f"agy offers {model} the levels {offered}, not {effort}"))
                self._agy["effort"] = effort

    async def _say_refused(self) -> None:
        """An effort agy's levels don't include, at a start or a turn: said, as update() reports it."""
        refused, self._level_refused = self._level_refused, []
        for item in refused:
            await self._deliver([Out(Notice, {"code": "effort_unsupported", "message": item.note})])

    async def update(self, *, model: str | None = None, effort: Effort | None = None) -> SupportReport:
        """Apply model and effort changes over ACP in the running process."""
        self._require_live()
        items: list[SupportItem] = []
        if model is not None and model != self.model:
            self.model = model
            self._spec = replace(self._spec, model=model)
            items.append(_item("update.model", "session/set_config_option model"))
        if effort is not None and effort != self._effort:
            self._effort = effort
            items.append(_item("update.effort", "session/set_config_option thought_level"))
        if items and self._handle is not None:
            try:
                await self._sync_settings()
            except (AcpError, RuntimeFailure, asyncio.TimeoutError) as exc:
                await self._deliver([Out(Notice, {"code": "settings_deferred", "message":
                                                  f"agy didn't take the change yet ({exc}); it is tried again "
                                                  "before the next message"})])
        refused = {i.feature for i in self._level_refused}
        items = [i for i in items if i.feature not in refused] + self._level_refused
        self._level_refused = []
        return SupportReport(items=tuple(items))


def _choose(options: object, *, allow: bool) -> dict[str, Any]:
    """The option agy offered for XO's answer: once, never always (a
    session-wide yes stays in XO, as on stream-json)."""
    kinds = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
    offered = [o for o in options if isinstance(o, Mapping)] if isinstance(options, list) else []
    for kind in kinds:
        for option in offered:
            if option.get("kind") == kind and isinstance(option.get("optionId"), str):
                return {"outcome": "selected", "optionId": option["optionId"]}
    return {"outcome": "cancelled"}


def _item(feature: str, mechanism: str) -> SupportItem:
    return SupportItem(feature=feature, support="native", mechanism=mechanism, enforced_by="cli")


__all__ = ["AcpSession", "AcpError"]
