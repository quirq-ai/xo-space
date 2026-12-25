from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import mimetypes
import os
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .transport import AcpConnection
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.wording import one_line, retry_notice, run_line, step_title, thinking_steps, unread

#: What XO's client takes beyond ACP's base: its ID-addressed compaction updates (``compaction_update``,
#: still marked unstable in ACP). A CLI that doesn't know the capability ignores it.
CLIENT_CAPABILITIES = {"session": {"compaction": {}}}

#: Tool names many CLIs share, and the kind XO reviews each as. A CLI's own
#: names come from its runtime (``AcpRuntime.tool_kinds``) and win over these.
TOOL_KINDS = {"bash": "command", "shell": "command", "run_terminal_cmd": "command",
              "read": "read", "read_file": "read", "readfile": "read", "grep": "search",
              "glob": "list", "edit": "edit_file", "write": "create_file", "delete": "delete_file",
              "webfetch": "web_fetch", "websearch": "web_search"}
#: ACP's own tool-call kinds.
ACP_KINDS = {"execute": "command", "edit": "edit_file", "delete": "delete_file", "read": "read",
             "search": "search", "fetch": "web_fetch"}
#: Where a tool's input names the file or folder it works on.
PATH_KEYS = ("file_path", "path", "target_file", "target_directory")
FILE_KINDS = ("create_file", "edit_file", "delete_file", "read")
#: Where it names what else a kind works on.
TARGET_KEYS = {"command": ("command",), "web_fetch": ("url",), "web_search": ("query",), "search": ("pattern", "query"),
               "list": ("pattern", *PATH_KEYS), "subagent": ("subagent_type", "agent")}
#: A step's title by kind; ``{}`` is its target.
TITLES = {"command": "{}", "read": "Read `{}`", "edit_file": "Edit `{}`", "create_file": "Write `{}`",
          "delete_file": "Delete `{}`", "list": "List `{}`", "search": "Search for `{}`", "web_fetch": "Read `{}`",
          "web_search": "Search the web for {}"}
#: What an open request is answered when the turn is stopped: ACP's "cancelled".
CANCELLED = {"outcome": {"outcome": "cancelled"}}
#: ACP stop reasons that end a turn failed, as a stream-json CLI's max-turns result does; any other ends it
#: completed ("cancelled": interrupted), as a refusal or an output limit in a successful result does there.
FAILED_STOPS = frozenset({"max_turn_requests"})
#: A turn's next step: the text or thinking before it is done.
NEXT_STEPS = (c.ToolInputDelta, c.ToolStarted, c.QuestionAsked, c.Notice, c.Error, c.TurnFinished)


class ApiFailure(c.RuntimeFailure):
    """A prompt that failed on the model's API (an overload, a 5xx), as a CLI's runtime marks it: the turn
    ends with one retryable ``Error`` (``code``: ``overloaded`` or ``api_error``) before it fails, so the
    engine queues the message again with backoff, as for any runtime's API failure."""

    def __init__(self, error_code, message):
        super().__init__("protocol", message, retryable=True)
        self.error_code = error_code

log = logging.getLogger(__name__)


@dataclasses.dataclass
class _Block:
    """The text or thinking streaming now."""

    cls: type                           # c.TextDelta or c.ThinkingDelta
    id: str
    message: str | None                 # the CLI's own message id, where it sends one
    started: float
    text: str = ""


class _Plain:
    """The runtime hooks of a CLI that adds nothing to ACP (``AcpRuntime`` has the same)."""

    tool_kinds: dict = {}
    internal_tools = frozenset()
    steer = None

    def requests(self):
        return {}

    def tool_name(self, call):
        return call.get("name")

    def invoked(self, name, args):
        return name, args

    def context(self, session, result):
        return None

    def outcome(self, raw):
        return None, None

    def notified(self, session, method, update):
        pass


def _target(kind, args, cwd):
    """What a tool call works on, as its row shows it: its command, file, URL or query."""
    value = next((args[key] for key in TARGET_KEYS.get(kind, PATH_KEYS)
                  if isinstance(args.get(key), str) and args[key].strip()), None)
    return os.path.normpath(os.path.join(cwd, value)) if value and kind in FILE_KINDS else value


def _existed(path, at):
    try:            # the step may have written it by now, and only a new file changes its folder's time
        return min(os.path.getmtime(path), os.path.getmtime(os.path.dirname(path))) < at
    except OSError:
        return False


def _title(kind, args, target):
    """A step's title: the agent's own words for it, else what it works on."""
    if kind in ("command", "subagent") and isinstance(args.get("description"), str) and args["description"].strip():
        return one_line(args["description"])
    if kind == "ask":
        asked = args.get("questions")
        first = asked[0].get("question") if isinstance(asked, list) and asked and isinstance(asked[0], dict) else None
        return one_line(first if isinstance(first, str) and first else "A question")
    if target and kind in TITLES:
        return one_line(TITLES[kind].format(os.path.basename(target) if kind in FILE_KINDS else target))
    return None


def wants(tool, kind, args, target, mcp):
    """What an approval card says the agent wants to do."""
    if mcp:
        return f"call `{mcp[1]}` on `{mcp[0]}`"
    if kind == "subagent" and (title := _title(kind, args, target)):
        return f"start a sub-agent: {title}"
    if not target or kind not in TITLES:
        return f"use {tool}"
    if kind == "command":
        return run_line(target)
    return one_line(TITLES[kind][0].lower() + TITLES[kind][1:].format(target))


def _printed(update):
    """A tool update's text."""
    contents = [b.get("content") for b in update.get("content") or () if isinstance(b, dict)]
    return "\n".join(x["text"] for x in contents if isinstance(x, dict) and isinstance(x.get("text"), str))


def usage_of(usage):
    """Accept normalized turn usage or decode an ACP usage dictionary."""
    if isinstance(usage, c.TokenUsage):
        return usage
    if not isinstance(usage, dict) or not ("inputTokens" in usage or "outputTokens" in usage):
        return None
    def count(*keys):
        value = next((usage[key] for key in keys if isinstance(usage.get(key), int)), 0)
        return max(0, value)
    cached = count("cachedReadTokens")
    written = count("cachedWriteTokens", "cacheCreationTokens")
    return c.TokenUsage(input=max(0, count("inputTokens") - cached - written), output=count("outputTokens"),
                        cache_read=cached, cache_write=written, reasoning=count("thoughtTokens", "reasoningTokens"))


def mcp_servers(spec: c.SessionSpec) -> list[dict]:
    servers = []
    for server in spec.mcp_servers:
        if server.transport == "stdio":
            servers.append(dict(name=server.name, command=server.command[0], args=list(server.command[1:]),
                                env=[dict(name=k, value=v) for k, v in server.env.items()]))
        else:
            headers = []
            if server.bearer_env:
                token = server.env.get(server.bearer_env)
                if not token:
                    raise c.RuntimeFailure("spec_refused", f"Missing credential for MCP server {server.name}")
                headers.append(dict(name="Authorization", value=f"Bearer {token}"))
            servers.append(dict(type="http", name=server.name, url=server.url, headers=headers))
    return servers


class AcpSession:
    def __init__(self, session_id, spec, host, report, process, *, guard=None, dialect=None, fingerprint=None):
        self.id = session_id
        self.spec = spec
        self.host = host
        self.report = report
        self._guard = guard
        #: The CLI's own additions to ACP: its tool names, extra requests and steering (its ``AcpRuntime``).
        self._dialect = dialect or _Plain()
        self._extra = dict(self._dialect.requests())
        self.state = "starting"
        self.native_id = ""
        self._seq = 0
        self._events = asyncio.Queue()
        self._task = None
        self._turn = None
        self._ending = False                # the CLI ended the turn, and the session isn't idle yet
        self._closing_for = None            # why the session closes itself: its turn fails for it
        self._block = None                  # ``_Block``
        self._blocks = 0                    # how many the turn has had
        self._last_text = ""                # the turn's last text that is done
        self._finishing = None              # ``finish``'s cancel
        self._stopped = False               # ``interrupt`` was called for the turn
        #: Messages that joined the turn, where the CLI says enough to know what its model has read: each
        #: with how many more responses end before it surely has.
        self._unread: list[tuple[str, int]] = []
        self._denied = set()
        self._open_tools = set()
        self._reviews = set()
        #: Each tool call of the turn as its ``tool_call`` updates gave it, for the permission requests
        #: that name it without its input.
        self._calls = {}
        self._closed = asyncio.Event()
        self._native_prompt = False
        self._context = None                # the turn's last usage_update: (used, size)
        self._options = []                  # the CLI's latest configOptions
        self._options_changed = asyncio.Event()     # also set when the CLI exits
        self._current_model = None
        #: The models ``session/new`` (or ``session/load``) offered: ACP's ``currentModelId`` and
        #: ``availableModels``, each as the CLI lists it (``AcpRuntime.context`` reads its window there).
        self.models = {}
        #: What its process signed in with as it spawned (``AcpRuntime.login_fingerprint``); None: no check.
        self._fingerprint = fingerprint
        self._rpc = AcpConnection(process, on_update=self._update, on_request=self._request)
        self._watcher = asyncio.create_task(self._watch(process))

    async def _watch(self, process):
        code = await process.wait()
        if self.state not in ("closing", "closed"):
            if self._task:
                await asyncio.gather(self._task, return_exceptions=True)
            if self.state not in ("closing", "closed"):
                self.state = "failed"
                self._options_changed.set()
                if self._guard:
                    await self._guard.close()
                self._emit(c.SessionClosed, reason="ACP process exited", exit_code=code)

    def _emit(self, cls, **payload):
        if cls in NEXT_STEPS and payload.get("run") is None:
            self.end_block()
        self._seq += 1
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self._events.put_nowait(cls(session=self.id, seq=self._seq, ts=now, native_id=self.native_id or None,
                                    turn_id=self._turn, **payload))

    async def events(self):
        while True:
            item = await self._events.get()
            yield item
            if isinstance(item, c.SessionClosed):
                break

    async def start(self, version, meta, *, identity):
        init = await self._rpc.call("initialize", dict(protocolVersion=1, clientCapabilities=CLIENT_CAPABILITIES,
                                                        clientInfo=dict(name="xo_space", version="1")))
        if init.get("protocolVersion") != 1:
            raise c.RuntimeFailure("protocol", "Unsupported ACP protocol version")
        if not any(method.get("id") == identity for method in init.get("authMethods", ())):
            raise c.RuntimeFailure("cli_too_old", "CLI did not advertise the expected ACP login method")
        params = dict(cwd=self.spec.cwd, mcpServers=mcp_servers(self.spec))
        if meta:
            params["_meta"] = meta
            self._native_prompt = "rules" in meta or "systemPromptOverride" in meta
        if self.spec.resume:
            if not init.get("agentCapabilities", {}).get("loadSession"):
                raise c.RuntimeFailure("unsupported", "ACP session loading unavailable")
            params["sessionId"] = self.spec.resume
        result = await self._rpc.call("session/load" if self.spec.resume else "session/new", params, timeout=60)
        self.native_id = self.spec.resume or result.get("sessionId")
        if not isinstance(self.native_id, str) or not self.native_id:
            raise c.RuntimeFailure("protocol", "ACP returned no session ID")
        self.state = "idle"
        models = result.get("models") if isinstance(result, dict) else None
        self.models = models if isinstance(models, dict) else {}
        current = self.models.get("currentModelId")
        self._current_model = current if isinstance(current, str) else None
        if not self._options:               # else the CLI has sent newer ones since it answered
            self._read_options(result)
        self._emit(c.SessionStarted, model=self.spec.model or (current if isinstance(current, str) else None),
                   cwd=self.spec.cwd, cli_version=version)

    async def _request(self, method, params):
        if method != "session/request_permission":
            handler = self._extra.get(method)
            if handler is None:
                raise NotImplementedError(method)
            return await handler(self, params)
        if self.state not in ("running", "waiting_host") or params.get("sessionId") != self.native_id:
            return CANCELLED
        given = params.get("toolCall") or {}
        # A CLI may name the call and leave out its input: what its own tool_call said fills that in, so the
        # review sees the real command or path.
        call = {**self._calls.get(given.get("toolCallId"), {}), **{k: v for k, v in given.items() if v}}
        tool, args = call.get("name") or call.get("title") or "tool", call.get("rawInput") or {}
        if self._internal(tool, args):
            return self._option(params, "allow_once")
        req = self._permission(tool, call.get("toolCallId"), args, self._tool_kind(call))
        decision = await self._decide(req)
        if decision is None:
            return CANCELLED
        allowed = decision.allow and not decision.updated_input and not decision.stop_turn
        return self._option(params, "allow_once" if allowed else "reject_once")

    @staticmethod
    def _option(params, kind):
        """The answer to a ``session/request_permission``: the CLI's option of ``kind``, else cancelled."""
        for option in params.get("options", []):
            if option.get("kind") == kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
        return CANCELLED

    def _kind_of(self, tool, kind="other"):
        """The kind XO reviews a tool as: its CLI's own name for it first, then the common names, then
        what the CLI said (``kind``)."""
        name = tool.lower()
        return self._dialect.tool_kinds.get(name) or TOOL_KINDS.get(name) or kind

    def _mcp_of(self, tool):
        """``(server, tool)`` when ``tool`` is one of the session's MCP tools (``server__tool``, with or
        without an ``mcp__`` prefix), else None."""
        qualified = tool.removeprefix("mcp__")
        for server in self.spec.mcp_servers:
            if qualified.startswith(server.name + "__") and len(qualified) > len(server.name) + 2:
                return server.name, qualified[len(server.name)+2:]
        return None

    def _internal(self, tool, args):
        """Whether the call runs one of its CLI's own tools that act on nothing outside the session
        (``AcpRuntime.internal_tools``), directly or through a wrapper."""
        inner, _args = self._dialect.invoked(tool, args if isinstance(args, dict) else {})
        return inner.lower() in self._dialect.internal_tools

    def _invoked(self, tool, args, kind):
        """The tool a call runs, its input and the kind XO reviews it as. A CLI that calls tools through
        one of its own (``AcpRuntime.invoked``) is reviewed as the tool it calls;
        the CLI's kind for the call then describes only the wrapper, so it is not used."""
        inner, inner_args = self._dialect.invoked(tool, args)
        if inner != tool:
            tool, args, kind = inner, inner_args if isinstance(inner_args, dict) else {}, "other"
        mcp = self._mcp_of(tool)
        return tool, args, ("mcp" if mcp else self._kind_of(tool, kind)), mcp

    def _permission(self, tool, key, args, kind="other"):
        tool, args, kind, mcp = self._invoked(tool, args, kind)
        path = next((args[k] for k in PATH_KEYS if isinstance(args.get(k), str)), None)
        if kind in ("edit_file", "create_file", "delete_file", "read") and not isinstance(path, str):
            kind = "other"
        return c.PermissionRequest(request_id=str(uuid4()), run=None, call_id=key, tool=tool, kind=kind,
                                   cwd=args.get("cwd") or args.get("working_directory") or self.spec.cwd,
                                   summary=wants(tool, kind, args, _target(kind, args, self.spec.cwd), mcp),
                                   description=args.get("description") if kind == "command" else None,
                                   input=args, paths=(path,) if isinstance(path, str) else (),
                                   command=args.get("command") if kind == "command" else None,
                                   url=args.get("url") if kind == "web_fetch" else None, mcp=mcp)

    async def tool_hook(self, event):
        if self.state not in ("running", "waiting_host") or not isinstance(event, dict):
            return False
        args = event.get("tool_input") or event.get("toolInput") or {}
        name = event.get("tool_name") or event.get("toolName")
        key = event.get("tool_use_id") or event.get("toolUseId")
        if not isinstance(name, str) or not isinstance(args, dict):
            return False
        if self.spec.permissions.mode not in c.REVIEWED_BY_HOST or self._internal(name, args):
            return True
        req = self._permission(name, key, args)
        if req.kind == "ask":
            return True              # its question tool: the question itself reaches the person (``ask``)
        decision = await self._decide(req)
        return decision is not None and decision.allow and not decision.updated_input and not decision.stop_turn

    async def _hold(self, ask):
        """The host's answer to ``ask`` (a coroutine), as long as it takes; None when the turn was stopped
        first, so the CLI is answered "cancelled" rather than left waiting (ACP ``session/cancel``)."""
        turn = self._turn
        held = asyncio.ensure_future(ask)
        self._reviews.add(held)
        self.state = "waiting_host"
        try:
            answer = await held
        except asyncio.CancelledError:
            if not held.cancelled() or asyncio.current_task().cancelling():
                raise
            return None                                   # the turn was stopped: its item is withdrawn
        finally:
            self._reviews.discard(held)
            if self.state == "waiting_host" and not self._reviews:
                self.state = "running"
        if turn != self._turn or self.state in ("closing", "closed", "failed"):
            return None
        return answer

    async def _decide(self, req):
        """The host's decision on ``req``; None when the turn ended first."""
        self._emit(c.PermissionRequested, request=req)
        decision = await self._hold(self.host.decide_permission(req))
        if decision is None:
            return None
        self._emit(c.PermissionResolved, request_id=req.request_id, decision=decision)
        if not decision.allow and req.call_id:
            self._denied.add(req.call_id)
        return decision

    async def call(self, method, params, *, timeout=15):
        """A request to the CLI, for its runtime's own methods (``AcpRuntime.steer``); raises
        ``RuntimeFailure`` when it fails or the CLI refuses it."""
        return await self._rpc.call(method, params, timeout=timeout)

    async def ask(self, questions, *, call_id=None):
        """Put a CLI's questions to the person (the contract's ``Question``
        entries: id, header, question, options, multi, secret) and return
        their answer, a mapping of question id to the chosen label(s) or
        typed text; None when the turn ended first or nothing came back. For
        a runtime's own question request (``AcpRuntime.requests``)."""
        if self.state not in ("running", "waiting_host") or not questions:
            return None
        question = c.Question(request_id=f"acp-{call_id or uuid4()}", run=None, questions=tuple(questions))
        self._emit(c.QuestionAsked, question=question)
        answer = await self._hold(self.host.answer_question(question))
        if not isinstance(answer, Mapping):
            return None
        self._emit(c.QuestionAnswered, request_id=question.request_id, answer=dict(answer))
        return answer

    def _chunk(self, cls, delta, message):
        """Each of the model's messages is its own block, never with the turn's id (to clients, the whole answer)."""
        block = self._block
        if block is None or block.cls is not cls or block.message != message:
            self.end_block()
            self._blocks += 1
            key = f"{self._turn}:{self._blocks}" + ("" if cls is c.TextDelta else ":t")
            block = self._block = _Block(cls, key, message, time.monotonic())
        block.text += delta
        titled = {"step_title": step_title(block.text)} if cls is c.ThinkingDelta else {}
        self._emit(cls, block_id=block.id, delta=delta, **titled)

    def end_block(self):
        """The open text or thinking is done: recorded whole, or dropped if it has no words."""
        block, self._block = self._block, None
        if block is None or not block.text.strip():
            return
        if block.cls is c.TextDelta:
            self._last_text = block.text
            self._emit(c.TextDone, block_id=block.id, text=block.text)
        else:
            self._emit(c.ThinkingDone, block_id=block.id, steps=thinking_steps(block.text),
                       duration_ms=int((time.monotonic() - block.started) * 1000))

    def _read_options(self, data):
        if isinstance(data.get("configOptions"), list):
            self._options = data["configOptions"]
            self._options_changed.set()

    async def options_until(self, settled):
        """Waits until ``settled(options)``, or until the CLI exits."""
        while self.state != "failed" and not settled(self._options):
            self._options_changed.clear()
            await self._options_changed.wait()

    def _update(self, method, params):
        if self.native_id and params.get("sessionId") != self.native_id:
            return
        data = params.get("update", {})
        if method == "session/update" and data.get("sessionUpdate") == "config_option_update":
            self._read_options(data)
            return
        if not self._turn:
            return
        if method != "session/update":
            self._dialect.notified(self, method, data)
            return
        kind = data.get("sessionUpdate")
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            delta = data.get("content", {}).get("text")
            if isinstance(delta, str) and delta:
                if kind == "agent_message_chunk":
                    self._chunk(c.TextDelta, delta, data.get("messageId"))
                elif self.spec.thinking != "off":
                    self._chunk(c.ThinkingDelta, delta, data.get("messageId"))
        elif kind in ("tool_call", "tool_call_update") and data.get("toolCallId"):
            key = data["toolCallId"]
            known = self._calls.setdefault(key, {"toolCallId": key, "at": time.time()})
            if kind == "tool_call":
                known["name"] = self._dialect.tool_name(data) or data.get("title")
            known.update({k: data[k] for k in ("title", "kind", "rawInput", "content") if data.get(k)})
            named = self._kind_of(known.get("name") or "")
            writing = data.get("status") == "pending"       # the model is still writing its input
            if kind == "tool_call" and (writing or named == "create_file"):
                known["pending"] = True         # the next update has its input, and what a write replaces
                if writing and named in ("create_file", "edit_file"):
                    self._emit(c.ToolInputDelta, call_id=key, bytes_so_far=0)
            elif kind == "tool_call" or known.pop("pending", False):
                self._started(key, known)
            text = _printed(data)
            if data.get("status") == "in_progress" and known.get("shown") == "command":
                before, known["printed"] = known.get("printed", ""), text       # each has all of it so far
                if new := text[len(before) if text.startswith(before) else 0:]:
                    self._emit(c.ToolOutputDelta, call_id=key, delta=new)
            if data.get("status") in ("completed", "failed"):
                self._open_tools.discard(key)
                self._calls.pop(key, None)
                raw = data.get("rawOutput")
                code, said = self._dialect.outcome(raw) if isinstance(raw, dict) else (None, None)
                failed = bool(code) or data["status"] == "failed"
                line = one_line((said if isinstance(said, str) else text).strip())
                if code:
                    line = f"exit {code}: {line}" if line else f"exit {code}"
                self._emit(c.ToolFinished, call_id=key,
                           status="denied" if key in self._denied else "error" if failed else "ok",
                           summary=line or None)
        elif kind == "usage_update":
            used, size = data.get("used"), data.get("size")
            if isinstance(used, int) and isinstance(size, int):
                self._context = (used, size)
            self._emit(c.Usage, usage=c.TokenUsage(context_tokens=used, context_window=size))
        elif kind == "compaction_update" and data.get("status") == "completed":
            self._emit(c.Notice, code="compacted", message="The CLI compacted the conversation's context")
        elif kind == "compaction_update" and data.get("status") == "failed":
            self._emit(c.Notice, code="compaction_failed",
                       message=str(data.get("error") or "The CLI couldn't compact the conversation's context"))
        elif kind not in ("plan",               # its own to-do list: XO's checklist is the one shown
                          "available_commands_update", "current_mode_update", "session_info_update",
                          "user_message_chunk", "compaction_update", "compaction_summary_chunk"):
            self._emit(c.Notice, code="unknown_wire", message=f"Unrecognized ACP update: {kind}")

    def _started(self, key, call):
        """The step's row, named alike whatever the CLI titles it."""
        name = call.get("name") or "tool"
        args = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        invoked, given, kind, mcp = self._invoked(name, args, self._tool_kind(call))
        target = "/".join(mcp) if mcp else _target(kind, given, self.spec.cwd)
        title = f"`{mcp[1]}` on `{mcp[0]}`" if mcp else _title(kind, given, target)
        if kind == "create_file" and target:
            diffs = [b for b in call.get("content") or () if isinstance(b, dict) and b.get("type") == "diff"]
            if any(b.get("oldText") for b in diffs) if diffs else _existed(target, call["at"]):
                kind = "edit_file"
        call["shown"] = kind
        self._open_tools.add(key)
        self._emit(c.ToolStarted, call_id=key, tool=target if mcp else name, kind=kind, target=target, input=args,
                   title=title or (invoked if invoked != name else call.get("title")) or "Tool call")

    @staticmethod
    def _tool_kind(call):
        return ACP_KINDS.get(call.get("kind"), "other")

    async def _check_login(self):
        """At a turn boundary: has what its process signs in with changed since
        it spawned? Reported once per change as a ``Notice`` with code
        ``credentials_changed``; the engine recycles the session (§0.79)."""
        if self._fingerprint is None:
            return False
        try:
            now = await asyncio.to_thread(self._dialect.login_fingerprint)
        except Exception:  # noqa: BLE001 - an unreadable setting never holds a turn back
            log.warning("acp session %s: its login fingerprint can't be read", self.id, exc_info=True)
            return False
        if now == self._fingerprint:
            return False
        self._fingerprint = now
        self._emit(c.Notice, code="credentials_changed",
                   message="the login or model settings changed since this process started; "
                           "recycle the session to use them")
        return True

    async def send(self, msg):
        if await self._check_login():         # a fresh process takes this message (the engine recycles)
            raise c.RuntimeFailure("credentials_changed", "the login or model settings changed since this process "
                                   "started; it restarts before this message", retryable=True)
        if self.state in ("running", "waiting_host") and self._dialect.steer and not msg.images:
            # A message sent mid-turn joins the running turn when the CLI takes one (``steer``).
            text = "\n\n".join(part for part in (msg.context, msg.text) if part)
            # A turn it has ended takes nothing more: nothing would read the message.
            if not self._ending and not self._finishing and await self._dialect.steer(self, text):
                return self._turn
            # Not taken: the message waits for this turn's end (the engine admits it then), never lost.
            raise c.RuntimeFailure("protocol", "The CLI didn't take the message mid-turn; it waits for the turn's end",
                                   retryable=True)
        if self.state != "idle":
            raise c.RuntimeFailure("protocol", "Session is busy or closed")
        prompt = []
        if self.spec.system_prompt and not self._native_prompt:
            prompt.append(dict(type="text", text=self.spec.system_prompt.text))
        prompt += [dict(type="text", text=unread(text)) for text, _ in self._unread]
        if msg.context:
            prompt.append(dict(type="text", text=msg.context))
        prompt.append(dict(type="text", text=msg.text))
        for path in msg.images:
            content = await asyncio.to_thread(Path(path).read_bytes)
            prompt.append(dict(type="image", mimeType=mimetypes.guess_type(path)[0] or "application/octet-stream",
                               data=base64.b64encode(content).decode("ascii")))
        self.state = "running"
        self._turn = str(uuid4())
        self._blocks, self._last_text = 0, ""
        self._finishing, self._stopped = None, False
        self._unread.clear()
        self._context = None
        self._denied.clear()
        self._calls.clear()
        self._emit(c.TurnStarted, origin=msg.origin)
        self._task = asyncio.create_task(self._prompt(prompt))
        return self._turn

    async def _prompt(self, prompt):
        try:
            while True:
                result = await self._rpc.call("session/prompt", dict(sessionId=self.native_id, prompt=prompt),
                                              timeout=None)
                finished = self._finishing is not None and not self._stopped
                if not (finished and self._unread):
                    break
                self._finishing.cancel()
                self._finishing = None
                prompt = [dict(type="text", text=text) for text, _ in self._unread]    # the CLI dropped them
                self._unread.clear()
            reason = result.get("stopReason")
            if not reason:
                raise c.RuntimeFailure("protocol", "Missing ACP stop reason")
            self.end_block()
            counted = usage_of(result.get("usage") or (result.get("_meta") or {}).get("usage"))
            self._context = self._context or self._dialect.context(self, result)
            if self._context and (counted is None or counted.context_tokens is None):
                # the prompt's totals carry no context size: keep the one the turn's usage_update (or its
                # CLI's own reading of the result, ``AcpRuntime.context``) gave
                used, size = self._context
                counted = dataclasses.replace(counted or c.TokenUsage(), context_tokens=used, context_window=size)
            if counted is not None:
                self._emit(c.Usage, usage=counted)
            status, error = "completed", None
            if reason == "cancelled" and not finished:
                status = "interrupted"
            elif reason in FAILED_STOPS:
                status, error = "failed", f"The CLI stopped the turn: {reason}"
            elif not self._stopped:
                self._unread.clear()        # a turn the CLI ended itself: its model has read them
            self._emit(c.TurnFinished, status=status, text=self._last_text, usage=counted, error=error)
        except Exception as exc:
            status, error = "failed", self._closing_for or str(exc)
            if isinstance(exc, ApiFailure):
                self._emit(c.Error, code=exc.error_code, message=str(exc), retryable=True, fatal=False)
            elif self.state in ("closing", "closed") and not self._closing_for:
                status, error = "interrupted", None     # XO closed it mid-turn: the engine gives the message back
            elif self._rpc.cli_ended and self.state not in ("closing", "closed"):
                # The CLI died mid-turn (not a close XO asked for): said as a crash, first, so the engine
                # gives the turn's message back to try again rather than counting it handled.
                self._emit(c.Error, code="process_died", message="The CLI exited during the turn",
                           fatal=True, retryable=True)
            self._emit(c.TurnFinished, status=status, error=error)
        finally:
            self._ending = True
            for task in self._reviews:
                task.cancel()
            for key in self._open_tools:
                self._emit(c.ToolFinished, call_id=key, status="cancelled")
            self._open_tools.clear()
            if self.state in ("running", "waiting_host"):
                await self._check_login()     # before its idle: the engine marks the recycle first
            self._emit(c.SessionIdle)
            self._turn = None
            self._ending = False
            if self.state in ("running", "waiting_host"):
                self.state = "idle"

    def retrying(self, status):
        self._emit(c.Notice, code="api_retry", message=retry_notice(status))

    def joined(self, text):
        """The CLI took a message into the turn. Its next request holds it: after the step that runs now,
        else after the response being written."""
        self._unread.append((text, 1 if self._open_tools else 2))

    def responded(self):
        """One of the model's responses is complete."""
        self.end_block()
        self._unread = [(text, more - 1) for text, more in self._unread if more > 1]

    def finish(self):
        """The model said all it will, but the CLI would ask it again: the turn ends here, completed."""
        if self._finishing is None:
            self._finishing = asyncio.create_task(self._cancel())

    async def interrupt(self, grace_s=10):
        self._stopped = True
        await self._cancel(grace_s)

    async def _cancel(self, grace_s=10):
        if self.state in ("running", "waiting_host"):
            await self._rpc.notify("session/cancel", {"sessionId": self.native_id})
            # ACP: after session/cancel the client answers every open request "cancelled"; a CLI that
            # waits for that answer would otherwise hold the turn open until the grace ran out.
            for held in list(self._reviews):
                held.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._task), grace_s)
            except TimeoutError:
                await self.close()

    async def close(self, grace_s=5):
        if self.state == "closing":
            await self._closed.wait()
            return
        if self.state == "closed":
            return
        was_failed = self.state == "failed"
        self.state = "closing"
        try:
            await self._rpc.close(grace_s)
            if self._task:
                await asyncio.gather(self._task, return_exceptions=True)
            await self._watcher
        finally:
            if self._guard:
                await self._guard.close()
            self.state = "closed"
            self._closed.set()
            if not was_failed:
                self._emit(c.SessionClosed, reason="closed")

    effort_option = None

    def running(self):
        def value(match):
            return next((o.get("currentValue") for o in self._options if isinstance(o, dict) and match(o)), None)
        model = value(lambda o: o.get("category") == "model" or o.get("id") == "model") or self._current_model
        effort = value(lambda o: self.effort_option is not None and o.get("id") == self.effort_option)
        if self.effort_option is None:
            effort = self.spec.effort       # no effort option to read: the effort it was launched with
        return (model if isinstance(model, str) else None, effort if isinstance(effort, str) else None)

    async def update(self, **changes):
        raise c.RuntimeFailure("unsupported", "Start a new session to change these settings")

    async def stop_run(self, run_id):
        raise c.RuntimeFailure("unsupported", "Individual run control unavailable")

    async def send_to_run(self, run_id, msg):
        raise c.RuntimeFailure("unsupported", "Individual run input unavailable")
