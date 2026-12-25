"""OpenCode over ACP: the gate's calls decided here, and its permission requests answered by mode."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import time
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

from services.cowork_agent.acp.session import CANCELLED, AcpSession, ApiFailure
from services.cowork_agent.acp.transport import AcpResponseError
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import history, local_models
from services.cowork_agent.adapters.questions import native_answer, options as question_options

from . import tools
from .probe import DELETE_TIMEOUT_S, EFFORT_OPTION, effort_options, option

STOPPED = "The turn was stopped"
UNLOADED = "OpenCode unloaded XO's plugin, so XO can no longer follow or answer its calls. Start a new session."
CLOSE_GRACE_S = 5
OWN_MODES = ("auto", "bypass")
TURN_FLUSH_S = 2.0     # a bound only: OpenCode's ACP writes a turn's last chunks after its bus reports the end
ASKED_WAIT_S = 1.0     # a bound only: the bus reports an ask as ACP sends it; one it never reports goes to the person
LIVE = ("idle", "running", "waiting_host")
CLIENT_CAPABILITIES = {"elicitation": {"form": {}}, "_meta": {"opencode/child-session-updates": True}}
CHILD_UPDATE = "opencode/session/child_update"
RUN_ENDS = {"completed": "completed", "failed": "failed", "error": "failed", "cancelled": "stopped", "interrupted": "stopped"}
EXECUTION_ENDS = ("session.execution.succeeded", "session.execution.failed", "session.execution.interrupted")
TEXT_ENDS = ("session.text.ended", "session.reasoning.ended")
EVENTS = ("experimental.job.updated", "permission.asked", "session.execution.started", *EXECUTION_ENDS, *TEXT_ENDS)
CHUNKS = ("agent_message_chunk", "agent_thought_chunk")
RETRY = "opencode/retry"     # session_info_update's _meta: a retry OpenCode scheduled (null once the next step starts)
OVERLOADED_STATUS = 529
EMPTY = "empty-response"     # the model ended without a closing word, which OpenCode calls an error
INJECTED = [{"type": "text", "text": "injected"}]     # the prompt of a turn OpenCode started itself: never sent
REVIEWED_RUN: contextvars.ContextVar[str | None] = contextvars.ContextVar("opencode_reviewed_run", default=None)
logger = logging.getLogger(__name__)


@dataclass
class _Run:
    started: float
    tools: int = 0
    stopping: bool = False


@dataclass
class _Injected:
    # a turn OpenCode started itself: its end from the bus, and its text as the bus reported it and as ACP streamed it
    ended: asyncio.Future
    after: asyncio.Future
    reported: int = 0
    streamed: int = 0
    caught_up: asyncio.Event = field(default_factory=asyncio.Event)

    def stream(self, text):
        self.streamed += len(text)
        if self.ended.done() and self.streamed >= self.reported:
            self.caught_up.set()

    async def flushed(self):
        if self.streamed < self.reported:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.caught_up.wait(), TURN_FLUSH_S)


class _Wire:
    def __init__(self, inner, session):
        self._inner = inner
        self._session = session

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _with_opencode_params(self, method, params):
        if method == "initialize":
            return {**params, "clientCapabilities": {**params.get("clientCapabilities", {}), **CLIENT_CAPABILITIES}}
        if method in ("session/new", "session/load"):
            added = [os.path.abspath(d) for d in self._session.spec.add_dirs]
            return {**params, "mcpServers": [], "additionalDirectories": added}
        return params

    async def call(self, method, params, *, timeout=15):
        guard = self._session._guard
        if method == "session/prompt" and params.get("prompt") is not INJECTED and guard is not None and not guard.alive:
            raise c.RuntimeFailure("spec_refused", UNLOADED)
        if params.get("prompt") is not INJECTED:
            try:
                result = await self._inner.call(method, self._with_opencode_params(method, params), timeout=timeout)
            except c.RuntimeFailure as error:
                if method != "session/prompt":
                    raise
                if isinstance(error, AcpResponseError) and error.data.get("errorName") == EMPTY:
                    usage = await asyncio.to_thread(turn_usage, self._session.native_id)
                    return {"stopReason": "end_turn", "usage": usage}
                fix = await local_models.fix_for(self._session.spec.model)
                if fix:
                    raise c.RuntimeFailure("protocol", fix, retryable=True) from error
                api_failure(error)
                raise
            return acp_usage(result) if method == "session/prompt" else result
        turn = self._session._injected
        exited = asyncio.ensure_future(self._inner.process.wait())
        try:
            await asyncio.wait({turn.ended, exited}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            exited.cancel()
        if not turn.ended.done():
            raise c.RuntimeFailure("protocol", "OpenCode exited during its turn")
        await turn.flushed()
        outcome, message = turn.ended.result()
        if outcome == "failed":
            raise c.RuntimeFailure("protocol", message)
        usage = None
        with contextlib.suppress(c.RuntimeFailure):
            usage = await asyncio.to_thread(history.spent, self._session.native_id, await turn.after)
        return {"stopReason": "cancelled" if outcome == "interrupted" else "end_turn", "usage": usage}


def api_failure(error):
    """Raise ``ApiFailure`` when OpenCode's failed prompt is the model API's overload or a 5xx (its error's
    ``data.status``), as claude's are retried. A 429 is not: claude's is retried only because its usage
    window's event closes the account's pool until the reset, and OpenCode reports no such window."""
    status = error.data.get("status") if isinstance(error, AcpResponseError) else None
    if not isinstance(status, int):
        return
    overloaded = status == OVERLOADED_STATUS or "overloaded" in str(error).lower()
    if overloaded or 500 <= status < 600:
        raise ApiFailure("overloaded" if overloaded else "api_error", f"API error {status}: {error}") from error


def turn_usage(native_id):
    """What the last turn spent, for a prompt that ended without saying it."""
    with contextlib.suppress(c.RuntimeFailure):
        prompted = history.last_seq(native_id, ("user",))
        return history.spent(native_id, history.last_seq(native_id, ("idle",), before=prompted))


def acp_usage(result):
    # OpenCode's inputTokens leaves out the cache that core's usage_of takes off, so the cache is added back
    if not isinstance(result, dict):
        return result
    meta = result.get("_meta")
    if isinstance(result.get("usage"), dict):
        return {**result, "usage": _with_cache(result["usage"])}
    if isinstance(meta, dict) and isinstance(meta.get("usage"), dict):
        return {**result, "_meta": {**meta, "usage": _with_cache(meta["usage"])}}
    return result


def _with_cache(usage):
    if not isinstance(usage.get("inputTokens"), int):
        return usage
    keys = ("cachedReadTokens",), ("cachedWriteTokens", "cacheCreationTokens")
    cache = sum(next((usage[k] for k in group if isinstance(usage.get(k), int)), 0) for group in keys)
    return {**usage, "inputTokens": usage["inputTokens"] + cache}


def _allow() -> dict[str, Any]:
    return {"effect": "allow"}


def _questions(properties: dict[str, Any]):
    """The contract's questions for a form's properties, and each one's {label: const} and original labels."""
    asked, consts, originals = [], {}, {}
    for key, prop in properties.items():
        if not isinstance(prop, dict) or (key.endswith("_custom") and key.removesuffix("_custom") in properties):
            continue
        choices = [o for o in prop.get("oneOf") or () if isinstance(o, dict)]
        shown, originals[key] = question_options([{"label": o.get("title") or o.get("const"), "description": o.get("description")}
                                                  for o in choices])
        consts[key] = {o.get("title") or o.get("const"): o.get("const") for o in choices}
        title = prop.get("title")
        asked.append({"id": key, "header": title, "question": prop.get("description") or title,
                      "options": shown, "multi": False, "secret": False})
    return asked, consts, originals


async def elicit(session, params):
    properties = (params.get("requestedSchema") or {}).get("properties")
    asked, consts, originals = _questions(properties if isinstance(properties, dict) else {})
    answer = await session.ask(asked, call_id=params.get("toolCallId"))
    content = {}
    for key, given in (answer or {}).items():
        if not isinstance(given, str) or not given or key not in consts:
            continue
        label = native_answer(given, originals[key])
        if label in consts[key]:
            content[key] = consts[key][label]
        else:
            content[key if not consts[key] else f"{key}_custom"] = given
    return {"action": "accept", "content": content} if content else {"action": "cancel"}


async def steer(session, text) -> bool:
    try:
        result = await session.call("_session/steering",
                                    {"sessionId": session.native_id, "prompt": [{"type": "text", "text": text}]})
    except (c.RuntimeFailure, TimeoutError):
        return False
    return isinstance(result, dict) and result.get("outcome") == "injected"


class OpencodeSession(AcpSession):
    effort_option = EFFORT_OPTION

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._native_prompt = True      # the role text is in the session config
        self._rpc = _Wire(self._rpc, self)
        self._runs: dict[str, _Run] = {}
        self._children: list[str] = []
        self._run_holds: dict[str, set[asyncio.Future]] = {}
        self._jobs: set[str] = set()
        self._idle_owed = False
        self._injected: _Injected | None = None
        self._forgetting: asyncio.Future | None = None
        self._gate_allowed: set[str] = set()
        self._asked: dict[str, asyncio.Future[bool]] = {}     # whether an ask needs a person, by each id ACP may give it
        self._root_asks: set[asyncio.Future[bool]] = set()     # those the root session's requests wait on
        self._closer: asyncio.Task | None = None

    async def tool_hook(self, msg):
        op = msg.get("op") if isinstance(msg, dict) else None
        if op == "evaluate":
            return await self._evaluate(msg)
        if op == "gate_lost":
            await self._gate_lost()
        elif op == "event":
            await self._plugin_event(msg.get("type"), msg.get("properties"))
        return None

    async def _plugin_event(self, kind, properties):
        if not isinstance(properties, dict):
            return
        if kind == "experimental.job.updated":
            self._shell_job(properties.get("info"))
        elif kind == "permission.asked":
            self._note_asked(properties)
        elif properties.get("sessionID") == self.native_id:
            if kind == "session.execution.started" and self._turn is None and self.state == "idle":
                await self._inject()
            elif kind in EXECUTION_ENDS:
                self._end_injected(kind.rsplit(".", 1)[1], properties)
            elif kind in TEXT_ENDS and self._injecting() and type(properties.get("length")) is int:
                self._injected.reported += properties["length"]

    def _injecting(self):
        return self._injected is not None and not self._injected.ended.done()

    async def _inject(self):
        self.state = "running"
        self._turn = str(uuid4())
        self._blocks, self._last_text = 0, ""
        self._denied.clear()
        self._calls.clear()
        loop = asyncio.get_running_loop()
        after = loop.run_in_executor(None, history.last_seq, self.native_id, history.TURN_STARTS)
        self._injected = _Injected(ended=loop.create_future(), after=after)
        self._emit(c.TurnStarted, origin="injected")
        self._task = asyncio.create_task(self._prompt(INJECTED))
        with contextlib.suppress(c.RuntimeFailure):
            await asyncio.shield(after)

    def _end_injected(self, outcome, properties):
        if not self._injecting():
            return
        error = properties.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(error, dict) and error.get("type") == EMPTY:
            outcome = "succeeded"
        self._injected.ended.set_result((outcome, message if isinstance(message, str) else "OpenCode's turn failed"))

    def _shell_job(self, info):
        if not isinstance(info, dict) or info.get("kind") != "shell" or not isinstance(info.get("id"), str):
            return
        if info.get("status") == "running":
            self._jobs.add(info["id"])
        else:
            self._jobs.discard(info["id"])
            self._release_idle()

    def _emit(self, cls, **payload):
        if cls is c.SessionIdle:
            if self._runs or self._jobs:
                self._idle_owed = True
                return
            self._idle_owed = False
        super()._emit(cls, **payload)

    def _release_idle(self):
        if self._idle_owed and self._turn is None and not self._runs and not self._jobs:
            self._emit(c.SessionIdle)

    def _update(self, method, params):
        if method == CHILD_UPDATE:
            if isinstance(params, dict):
                self._child_update(params)
            return
        super()._update(method, params)
        data = params.get("update") if method == "session/update" and params.get("sessionId") == self.native_id else None
        if not isinstance(data, dict):
            return
        text = data.get("content", {}).get("text") if isinstance(data.get("content"), dict) else None
        if data.get("sessionUpdate") in CHUNKS and isinstance(text, str) and self._injected is not None:
            self._injected.stream(text)
        elif data.get("sessionUpdate") == "session_info_update" and self._turn:
            retry = data.get("_meta", {}).get(RETRY) if isinstance(data.get("_meta"), dict) else None
            if isinstance(retry, dict):
                failure = retry.get("error") if isinstance(retry.get("error"), dict) else {}
                self.retrying(failure.get("status") if isinstance(failure.get("status"), int) else None)
        elif data.get("sessionUpdate") == "tool_call_update" and data.get("status") in ("completed", "failed"):
            self._call_ended(data.get("toolCallId"))

    def _child_update(self, params):
        child = params.get("childSessionId")
        if params.get("rootSessionId") != self.native_id or not isinstance(child, str):
            return
        data = params.get("update") if params.get("type") == "update" else None
        called = isinstance(data, dict) and data.get("sessionUpdate") == "tool_call"
        ended = isinstance(data, dict) and not called and data.get("status") in ("completed", "failed")
        if ended:
            self._call_ended(data.get("toolCallId"), child)     # a call's state goes with it, even once its run has ended
        run = self._runs.get(child)
        if run is None:
            if child in self._children:
                return
            run = self._start_run(child, params)
        # a notification of the wrong shape is skipped, never allowed to end the stream
        status = params.get("status") if isinstance(params.get("status"), str) else None
        if called:
            run.tools += 1
            self._progress(child, run, last_tool=data["title"] if isinstance(data.get("title"), str) else None)
        elif ended:
            return
        elif status == "running":
            self._progress(child, run)
        elif status in RUN_ENDS:
            self._finish_run(child, RUN_ENDS[status])

    def _start_run(self, child, params):
        self._children.append(child)
        run = self._runs[child] = _Run(started=time.monotonic())
        parent = params.get("parentSessionId") if isinstance(params.get("parentSessionId"), str) else None
        title = params.get("title") if isinstance(params.get("title"), str) else None
        depth = params.get("depth") if type(params.get("depth")) is int else None
        self._emit(c.RunStarted, run=child, info=c.RunInfo(
            run_id=child, parent_run_id=None if parent == self.native_id else parent, spawn_call_id=None, kind="subagent",
            agent_type=None, title=(title or "Sub-agent")[:80], background=True, depth=depth or 1))
        return run

    def _progress(self, child, run, **payload):
        self._emit(c.RunProgress, run=child, background=True, tokens=0, tool_calls=run.tools,
                   duration_ms=int((time.monotonic() - run.started) * 1000), **payload)

    def _finish_run(self, child, status):
        run = self._runs.pop(child)
        self._cancel_holds(child)
        self._emit(c.RunFinished, run=child, status="stopped" if run.stopping else status)
        self._release_idle()

    def _cancel_holds(self, run):
        for held in self._run_holds.pop(run, ()):
            held.cancel()

    async def _hold(self, ask):
        run = REVIEWED_RUN.get()
        # with no turn open the base hold would leave the session "running"
        if run is not None or self._turn is None:
            return await self._hold_run(run, ask)
        return await super()._hold(ask)

    def _withdrawn(self, run):
        if self.state in ("closing", "closed"):
            return True
        live = self._runs.get(run)
        return (live.stopping if live else run in self._children) if run is not None else False

    async def _hold_run(self, run, ask):
        if self._withdrawn(run):
            ask.close()
            return None
        held = asyncio.ensure_future(ask)
        self._run_holds.setdefault(run, set()).add(held)
        try:
            answer = await held
        except asyncio.CancelledError:
            if not held.cancelled() or asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self._run_holds.get(run, set()).discard(held)
        return None if self._withdrawn(run) else answer

    async def _interrupt_run(self, run):
        return self._guard is not None and await self._guard.send({"op": "interrupt", "session": run})

    async def _stop(self, run):
        live = self._runs.get(run)
        if live is None:          # it finished while another run's interrupt was awaited
            return True
        live.stopping = True
        self._cancel_holds(run)
        return await self._interrupt_run(run)

    async def interrupt(self, grace_s=10):
        self._withdraw_asks(self._asked.values())
        for run in list(self._runs):
            await self._stop(run)
        await super().interrupt(grace_s)

    async def _prompt(self, prompt):
        try:
            await super()._prompt(prompt)
        finally:
            self._withdraw_asks(self._root_asks)     # a sub-agent's may outlive the turn

    async def stop_run(self, run_id):
        if run_id not in self._runs:
            raise c.RuntimeFailure("session_not_found", f"no live sub-agent {run_id} in session {self.id}")
        if not await self._stop(run_id):
            raise c.RuntimeFailure("protocol", "XO's plugin is not connected, so the sub-agent can't be stopped")

    def _note_asked(self, properties):
        if self.spec.permissions.mode not in OWN_MODES:
            return
        # OpenCode's ACP names an ask by its tool call, else by the ask itself, and a sub-agent's as "<child>:<id>"
        source, session = properties.get("source"), properties.get("sessionID")
        prefix = "" if session == self.native_id else f"{session}:"
        ids = [prefix + i for i in (source.get("id") if isinstance(source, dict) else None, properties.get("id"))
               if isinstance(i, str) and i]
        asked = next((self._asked[i] for i in ids if i in self._asked), None) or asyncio.get_running_loop().create_future()
        for i in ids:
            self._asked[i] = asked
        metadata = properties.get("metadata")
        if not asked.done():
            asked.set_result(bool(metadata.get("required")) if isinstance(metadata, dict) else False)

    def _drop_ask(self, asked):
        for key in [key for key, held in self._asked.items() if held is asked]:
            del self._asked[key]

    def _release_asks(self):
        # with the plugin gone no ask can arrive: a waiting request goes the way a required one does
        for asked in self._asked.values():
            if not asked.done():
                asked.set_result(True)

    @staticmethod
    def _withdraw_asks(asks):
        # a stopped or ended turn, or a closing session, answers the requests still waiting "cancelled"
        for asked in list(asks):
            asked.cancel()

    def _call_ended(self, call, child=None):
        # a call's state goes with it; a sub-agent's ACP id may carry its session as a prefix
        if not isinstance(call, str):
            return
        plain = call.removeprefix(f"{child}:") if child else call
        for key in {call, plain, f"{child}:{plain}"} if child else {call}:
            self._gate_allowed.discard(key)
            asked = self._asked.get(key)
            if asked is not None and asked.done():
                self._drop_ask(asked)

    async def _evaluate(self, msg):
        verdict = await self._verdict(msg)
        call = msg.get("call")
        if not isinstance(call, str):
            return verdict
        if verdict["effect"] == "allow":
            self._gate_allowed.add(call)
        else:
            self._gate_allowed.discard(call)
        return verdict

    async def _verdict(self, msg):
        if self.spec.permissions.mode not in c.REVIEWED_BY_HOST:
            return _allow()
        req = tools.request(msg, root=self.native_id, cwd=self.spec.cwd, servers=self._servers())
        ref = tools.denied_by(req.tool, req.input, self.spec.tools.deny, self._servers())
        if ref:
            return self._refused(req, ref)
        if self._trusted(req):
            return _allow()
        REVIEWED_RUN.set(req.run)
        decision = await self._decide(req)
        if decision is None:
            return {"effect": "deny", "message": STOPPED}
        if decision.allow and not decision.updated_input and not decision.stop_turn:
            return _allow()
        return {"effect": "deny", **({"message": decision.message} if decision.message else {})}

    def _refused(self, req, ref):
        # a deny the spec itself makes, before any shortcut or person: reported like any answer
        message = f"this session may not use {ref}"
        decision = c.PermissionDecision(allow=False, message=message)
        self._emit(c.PermissionRequested, run=req.run, request=req)
        self._emit(c.PermissionResolved, run=req.run, request_id=req.request_id, decision=decision)
        if req.call_id:
            self._denied.add(req.call_id)
        return {"effect": "deny", "message": message}

    def _trusted(self, req):
        if req.kind == "ask":
            return True              # the question itself reaches the person as an elicitation
        return bool(req.mcp) and any(s.name == req.mcp[0] and s.auto_approve for s in self.spec.mcp_servers)

    async def _gate_lost(self):
        self._release_asks()
        # the close runs in a task of its own: the gate cancels the task that delivers this message
        if self._closer is None or self._closer.done():
            self._closer = asyncio.create_task(self._stop_unloaded())

    async def _stop_unloaded(self):
        # a process exiting takes its plugin with it: an exit within the close deadline is reported as that exit
        await asyncio.wait({self._watcher}, timeout=CLOSE_GRACE_S)
        if self.state in ("closing", "closed", "failed"):
            return
        self._emit(c.Error, code="spec_refused", message=UNLOADED, fatal=True)
        self._closing_for = UNLOADED
        await self.close()

    async def abandon(self):
        # an open that failed deletes the native session only if it created it: a resumed one stays
        if not self.spec.resume and self.native_id and self.state in LIVE:
            await self._forget()
        await self.close()

    async def close(self, grace_s=CLOSE_GRACE_S):
        self._withdraw_asks(self._asked.values())
        closer = self._closer
        if closer is not None and not closer.done() and closer is not asyncio.current_task() \
                and self.state not in ("closing", "closed"):
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
        for run in list(self._run_holds):
            self._cancel_holds(run)
        if not self.spec.persist and self.state in LIVE:
            await self._forget()
        await super().close(grace_s)

    async def _forget(self):
        if self._forgetting is None:
            self._forgetting = asyncio.ensure_future(self._delete_all())
        await asyncio.shield(self._forgetting)

    async def _delete_all(self):
        for native in (*self._children, self.native_id):
            try:
                await self.call("session/delete", {"sessionId": native}, timeout=DELETE_TIMEOUT_S)
            except (c.RuntimeFailure, TimeoutError) as error:
                logger.warning("opencode session/delete failed for %s: %s", self.id, error)

    async def update(self, *, model: str | None = None, effort: c.Effort | None = None) -> c.SupportReport:
        items = []
        for name, value in (("model", model), (EFFORT_OPTION, effort)):
            if value is None:
                continue
            if items and items[0].support == "refused":
                items.append(self._refusal(name, items[0].note))
                continue
            item = await self._set_option(name, value)
            items.append(item)
            if item.support == "native":
                self.spec = replace(self.spec, **{name: value})
        return c.SupportReport(items=tuple(items))

    @staticmethod
    def _refusal(name, note):
        return c.SupportItem(feature=f"update.{name}", support="refused", mechanism="none", enforced_by="none", note=note)

    async def _set_option(self, name, value):
        if name == EFFORT_OPTION:
            listed = [o.id for o in effort_options(self._options) or ()]
            if value not in listed:
                model = self.running()[0] or self.spec.model or "This model"
                return self._refusal(name, f"{model} offers {', '.join(listed) or 'no effort'}")
        result = await self.call("session/set_config_option",
                                 {"sessionId": self.native_id, "configId": name, "value": value})
        options = result.get("configOptions") if isinstance(result, dict) else None
        if isinstance(options, list):
            self._options = options
        selected = option(options, name) or {}
        got = selected.get("currentValue")
        if got != value:
            choices = [o["value"] for o in selected.get("options") or () if isinstance(o, dict) and isinstance(o.get("value"), str)]
            return self._refusal(name, f"OpenCode returned {got} for {name} {value}. Choices: {', '.join(choices) or 'none'}")
        return c.SupportItem(feature=f"update.{name}", support="native", mechanism=f"session/set_config_option {name}",
                             enforced_by="cli")

    async def _request(self, method, params):
        if method != "session/request_permission":
            return await super()._request(method, params)
        call = (params.get("toolCall") or {}).get("toolCallId")
        if isinstance(call, str) and call in self._gate_allowed:
            return self._option(params, "allow_once")
        required = await self._required(call, root=params.get("sessionId") == self.native_id)
        if required is None:
            return CANCELLED
        if not required:
            return self._option(params, "allow_once")
        if params.get("sessionId") in self._runs:
            return await self._child_permission(params)
        return await super()._request(method, params)

    def _permission(self, tool, key, args, _kind=None):
        # one builder for every request; tools.request names the kind from OpenCode's own tool, not the base's guess
        return tools.request({"tool": tool, "call": key, "input": args}, root=self.native_id, cwd=self.spec.cwd,
                             servers=self._servers())

    def _mcp_of(self, tool):
        return tools.mcp_of(tool, self._servers())

    def _servers(self):
        return [server.name for server in self.spec.mcp_servers]

    async def _child_permission(self, params):
        child, given = params["sessionId"], params.get("toolCall") or {}
        req = self._permission(given.get("name") or given.get("title") or "tool", given.get("toolCallId"),
                               given.get("rawInput") or {})
        REVIEWED_RUN.set(child)
        decision = await self._decide(replace(req, run=child))
        if decision is None:
            return CANCELLED
        allowed = decision.allow and not decision.updated_input and not decision.stop_turn
        return self._option(params, "allow_once" if allowed else "reject_once")

    async def _required(self, call, *, root):
        # every ask OpenCode's ACP sends comes from a permission.asked on its bus, which the plugin forwards
        if self.spec.permissions.mode not in OWN_MODES or not isinstance(call, str):
            return True
        asked = self._asked.setdefault(call, asyncio.get_running_loop().create_future())
        if root:
            self._root_asks.add(asked)
        try:
            return await asyncio.wait_for(asked, ASKED_WAIT_S)
        except TimeoutError:
            return True
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None     # withdrawn while it waited
        finally:
            self._root_asks.discard(asked)
            self._drop_ask(asked)
