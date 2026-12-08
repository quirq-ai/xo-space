"""OpenAI chat-completions runtime for Storm, including its real MCP comms tools.

The model server only receives text and tool schemas. XO executes tools and
enforces role, path and permission boundaries; model output is never executable.
"""
from __future__ import annotations

import asyncio
import dataclasses
import fnmatch
import json
import os
import uuid
from pathlib import Path

import httpx

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.local import config, support, tools as files
from services.storage.paths import quirq_state_dir
from services.storage.atomic_write import write_json_atomic
from services.timestamps import now_iso

VERSION = "OpenAI-compatible HTTP"
MAX_TOOL_ROUNDS = 24


def system_prompt(spec: c.SessionSpec) -> str:
    """Adapt role sequencing to this runtime's strict terminal-tool protocol."""
    text = (spec.system_prompt.text + "\n\n") if spec.system_prompt else ""
    text += ("You run in XO Space with a local model. Use the provided tools for real work. "
             "Your file tools are scoped to the working folder. Do not claim actions without tool results. "
             "When XO comms tools are present, use them to speak to the owner; bare text reaches no one. ")
    terminal = sorted(f"{server.name}/{tool}" for server in spec.mcp_servers for tool in server.terminal_tools)
    if terminal:
        text += ("Local runtime protocol: each successful terminal call finishes this input immediately. "
                 "The terminal tools in THIS session are: " + ", ".join(terminal) + ". "
                 "Finish real file work and any nonterminal bookkeeping before calling a terminal tool. "
                 "This protocol overrides the role's initial-progress sequence: when update_status is terminal, "
                 "omit the initial progress checklist for a short task. Write/read the actual file first, then "
                 "use the appropriate terminal tool to deliver the result. ")
    text += ("No shell, web or native CLI subagents are available. XO's create_task tool, when provided, "
             "starts a real thread and remains available: coordinators must use it to delegate file changes "
             "before posting an acknowledgement. Reply in the owner's language.")
    return text


def _history_path(native_id: str) -> Path:
    try:
        safe_id = str(uuid.UUID(native_id))
    except (ValueError, TypeError, AttributeError):
        raise c.RuntimeFailure("session_not_found", "Invalid local-model session id.") from None
    return quirq_state_dir() / "local-model" / "sessions" / f"{safe_id}.json"


def _load(native_id: str) -> dict:
    try:
        doc = json.loads(_history_path(native_id).read_text(encoding="utf-8"))
        if not isinstance(doc.get("messages"), list):
            raise ValueError("messages")
        return doc
    except (OSError, ValueError):
        raise c.RuntimeFailure("session_not_found", "That local-model transcript is unavailable.") from None


class LocalSession:
    def __init__(self, spec: c.SessionSpec, host: c.Host, session_id: str, settings: dict):
        self.id, self.spec, self.host, self.settings = session_id, spec, host, settings
        self.native_id = spec.resume or str(uuid.uuid4())
        self.report = support.check(spec)
        self.state = "idle"
        self._seq = 0
        self._turn_id = None
        self._events = asyncio.Queue()
        self._task = None
        self._servers: dict[str, dict] = {}
        self._catalog: dict[str, tuple] = {}
        self._history = _load(self.native_id)["messages"] if spec.resume else []
        self._emit(c.SessionStarted, model=self.model, cwd=spec.cwd, cli_version=VERSION)

    @property
    def model(self):
        return self.spec.model or self.settings["model"]

    def _emit(self, cls, **values):
        self._seq += 1
        self._events.put_nowait(cls(session=self.id, native_id=self.native_id, ts=now_iso(), seq=self._seq,
                                   turn_id=self._turn_id, **values))

    async def events(self):
        while True:
            event = await self._events.get()
            yield event
            if isinstance(event, c.SessionClosed):
                return

    async def send(self, msg: c.UserInput) -> str:
        if self.state in ("closed", "closing", "failed"):
            raise c.RuntimeFailure("process_died", "The local-model session is closed.")
        if self._task and not self._task.done():
            raise c.RuntimeFailure("protocol", "This session is busy; queue the next message in XO.")
        if msg.images:
            raise c.RuntimeFailure("unsupported", "The local runtime currently accepts text attachments only.")
        self._turn_id = str(uuid.uuid4())
        self.state = "running"
        self._task = asyncio.create_task(self._drive(msg))
        return self._turn_id

    async def _rpc(self, client, server: c.McpServer, method: str, params: dict):
        headers = {"Accept": "application/json, text/event-stream"}
        if server.bearer_env:
            bearer = server.env.get(server.bearer_env, "")
            if bearer:
                headers["Authorization"] = f"Bearer {bearer}"
        state = self._servers.setdefault(server.name, {})
        if state.get("session"):
            headers["Mcp-Session-Id"] = state["session"]
        if method != "initialize":
            headers["MCP-Protocol-Version"] = "2025-03-26"
        response = await client.post(server.url, headers=headers,
                                     json={"jsonrpc": "2.0", "id": uuid.uuid4().hex,
                                           "method": method, "params": params}, timeout=60)
        if response.status_code >= 400:
            raise ValueError(f"MCP {server.name} returned HTTP {response.status_code}")
        if response.headers.get("Mcp-Session-Id"):
            state["session"] = response.headers["Mcp-Session-Id"]
        if "text/event-stream" in response.headers.get("content-type", ""):
            rows = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
            packet = next((json.loads(row) for row in rows if row and row != "[DONE]"), {})
        else:
            packet = response.json()
        if packet.get("error"):
            raise ValueError(f"MCP {server.name} refused {method}")
        return packet.get("result") or {}

    async def _tool_list(self, client):
        if self.spec.tools.preset == "none":
            self._catalog = {}
            return []
        listed = files.definitions(self.spec)
        self._catalog = {t["function"]["name"]: ("file", t["function"]["name"], None) for t in listed}
        for tool in self.spec.host_tools:
            if tool.name in self._catalog:
                raise ValueError("Duplicate local host-tool name")
            listed.append({"type": "function", "function": {"name": tool.name, "description": tool.description,
                            "parameters": dict(tool.input_schema)}})
            self._catalog[tool.name] = ("host", tool.name, None)
        for index, server in enumerate(self.spec.mcp_servers):
            if not self._servers.get(server.name, {}).get("ready"):
                await self._rpc(client, server, "initialize", {"protocolVersion": "2025-03-26",
                                "capabilities": {}, "clientInfo": {"name": "xo-local-model", "version": "1"}})
                self._servers[server.name]["ready"] = True
            catalog = await self._rpc(client, server, "tools/list", {})
            for number, tool in enumerate(catalog.get("tools") or []):
                name = tool.get("name")
                if not isinstance(name, str):
                    continue
                ref = f"mcp:{server.name}/{name}"
                if any(fnmatch.fnmatchcase(ref, pattern) for pattern in self.spec.tools.deny):
                    continue
                alias = f"mcp{index}_{number}_{name}"[:64]
                # JSON tool names permit only these characters across local servers.
                alias = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "_-") else "_" for ch in alias)
                listed.append({"type": "function", "function": {"name": alias,
                                "description": tool.get("description") or name,
                                "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}}}})
                self._catalog[alias] = ("mcp", name, server)
        return listed

    async def _tool(self, client, call):
        call_id = call.get("id") or uuid.uuid4().hex
        function = call.get("function") or {}
        alias = function.get("name", "")
        target = self._catalog.get(alias)
        name = target[1] if target else alias
        try:
            args = json.loads(function.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must be a JSON object")
            self._emit(c.ToolStarted, call_id=call_id, tool=name,
                       kind="mcp" if target and target[0] == "mcp" else
                       {"read_file": "read", "list_files": "list", "search_files": "search",
                        "write_file": "edit_file"}.get(name, "other"),
                       title=name.replace("_", " "), target=args.get("path"), input=args)
            if not target:
                raise ValueError("The model requested a tool unavailable in this session")
            kind, name, server = target
            if kind == "file":
                result = await files.execute(self.spec, self, call_id, name, args)
            elif kind == "host":
                result = await self.host.call_tool(call_id, name, args)
            else:
                # Core's auto-approved comms mount is role-bound and checks every call.
                ref = f"mcp:{server.name}/{name}"
                explicitly_asked = any(fnmatch.fnmatchcase(ref, pattern) for pattern in self.spec.tools.ask)
                if not server.auto_approve or explicitly_asked:
                    decision = await self.decide_permission(c.PermissionRequest(
                        request_id=call_id, call_id=call_id, run=None, tool=name, kind="mcp",
                        summary=f"call {server.name}/{name}", input=args, cwd=self.spec.cwd,
                        mcp=(server.name, name)))
                    if not decision.allow:
                        result = c.ToolResult(content=decision.message or "XO refused this tool call.", is_error=True)
                    else:
                        result = await self._call_mcp(client, server, name, args)
                else:
                    result = await self._call_mcp(client, server, name, args)
            self._emit(c.ToolFinished, call_id=call_id, status="error" if result.is_error else "ok",
                       summary=result.content[:300])
            terminal = bool(target[0] == "mcp" and name in target[2].terminal_tools and not result.is_error)
            return result, terminal
        except asyncio.CancelledError:
            self._emit(c.ToolFinished, call_id=call_id, status="cancelled")
            raise
        except (ValueError, OSError, httpx.HTTPError, UnicodeError) as exc:
            # These messages contain no request headers or upstream response body.
            message = str(exc)[:500] if not isinstance(exc, httpx.HTTPError) else "The tool's HTTP call failed."
            self._emit(c.ToolFinished, call_id=call_id, status="error", summary=message)
            return c.ToolResult(content=message, is_error=True), False

    async def _call_mcp(self, client, server, name, args):
        answer = await self._rpc(client, server, "tools/call", {"name": name, "arguments": args})
        text = "\n".join(block.get("text", "") for block in answer.get("content", []) if block.get("type") == "text")
        return c.ToolResult(content=text[:32000], is_error=bool(answer.get("isError")))

    async def decide_permission(self, request):
        self._emit(c.PermissionRequested, request=request)
        self.state = "waiting_host"
        try:
            decision = await self.host.decide_permission(request)
        except Exception:
            decision = c.PermissionDecision(allow=False, message="XO could not check this action's permission.")
        finally:
            if self.state == "waiting_host":
                self.state = "running"
        self._emit(c.PermissionResolved, request_id=request.request_id, decision=decision)
        return decision

    async def _completion(self, client, messages, tools):
        headers = {"Authorization": f"Bearer {self.settings['api_key']}"} if self.settings.get("api_key") else {}
        body = {"model": self.model, "messages": messages, "stream": True, "max_tokens": 4096,
                "temperature": 0.3, "stream_options": {"include_usage": True}}
        # Deliberately opt-in: this is a llama.cpp template setting, rather
        # than part of the portable OpenAI API. Generic servers receive none.
        if os.getenv("XO_LOCAL_LLAMA_CPP_NO_THINKING", "").strip().lower() in ("1", "true", "yes"):
            body["chat_template_kwargs"] = {"enable_thinking": False}
        if tools:
            body["tools"], body["tool_choice"] = tools, "auto"
        if self.spec.output_schema and not tools:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "response", "schema": dict(self.spec.output_schema)}}
        text, calls, usage = "", {}, {}
        block_id = uuid.uuid4().hex
        async with client.stream("POST", self.settings["base_url"] + "/chat/completions",
                                  headers=headers, json=body, timeout=httpx.Timeout(600, connect=10)) as response:
            if response.status_code >= 400:
                raise ValueError(f"Local model returned HTTP {response.status_code}. Check its model and tool support.")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                if not raw:
                    continue
                packet = json.loads(raw)
                usage = packet.get("usage") or usage
                if packet.get("error"):
                    raise ValueError("Local model reported an inference error.")
                for choice in packet.get("choices") or []:
                    delta = choice.get("delta") or {}
                    words = delta.get("content") or ""
                    if words:
                        text += words
                        self._emit(c.TextDelta, block_id=block_id, delta=words)
                    for tool in delta.get("tool_calls") or []:
                        accumulated = calls.setdefault(tool.get("index", 0), {"id": "", "type": "function",
                                                       "function": {"name": "", "arguments": ""}})
                        if tool.get("id"):
                            accumulated["id"] = tool["id"]
                        for key in ("name", "arguments"):
                            accumulated["function"][key] += (tool.get("function") or {}).get(key) or ""
        if text:
            self._emit(c.TextDone, block_id=block_id, text=text)
        return text, list(calls.values()), usage

    async def _drive(self, msg):
        self._emit(c.TurnStarted, origin=msg.origin)
        status, error, final_text = "completed", None, ""
        total_in = total_out = last_in = 0
        try:
            self._history.append({"role": "user", "content": "\n\n".join(p for p in (msg.context, msg.text) if p)})
            messages = [{"role": "system", "content": system_prompt(self.spec)}, *self._history]
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                tool_list = await self._tool_list(client)
                for _ in range(MAX_TOOL_ROUNDS):
                    text, calls, usage = await self._completion(client, messages, tool_list)
                    last_in = int(usage.get("prompt_tokens") or 0)
                    total_in += last_in
                    total_out += int(usage.get("completion_tokens") or 0)
                    final_text = text
                    assistant = {"role": "assistant", "content": text or None}
                    if calls:
                        assistant["tool_calls"] = calls
                    messages.append(assistant)
                    self._history.append(assistant)
                    terminal = False
                    for call in calls:
                        if terminal:
                            result = c.ToolResult(content="Turn ended after the prior terminal tool.", is_error=True)
                        else:
                            result, terminal = await self._tool(client, call)
                        row = {"role": "tool", "tool_call_id": call["id"], "content": result.content}
                        messages.append(row)
                        self._history.append(row)
                    if terminal or not calls:
                        break
                else:
                    raise ValueError("Local model reached 24 tool rounds without finishing; send a follow-up to continue.")
        except asyncio.CancelledError:
            status, error = "interrupted", "Stopped by the owner."
        except Exception as exc:
            status = "failed"
            error = ("The local-model HTTP request failed. Check that its server is running."
                     if isinstance(exc, httpx.HTTPError) else str(exc)[:500])
            self._emit(c.Error, code="protocol", message=error)
        finally:
            # An interrupt between a tool request and its answer must leave a
            # transcript the server can resume (OpenAI requires every tool id).
            pending = set()
            for row in self._history:
                if row["role"] == "assistant":
                    pending.update(call["id"] for call in row.get("tool_calls") or [])
                elif row["role"] == "tool":
                    pending.discard(row["tool_call_id"])
            self._history.extend({"role": "tool", "tool_call_id": call_id,
                                  "content": "The turn was interrupted before the tool returned."}
                                 for call_id in sorted(pending))
            if self.spec.persist:
                try:
                    await asyncio.to_thread(write_json_atomic, _history_path(self.native_id), {
                        "cwd": self.spec.cwd, "updated_at": now_iso(), "messages": self._history})
                except OSError:
                    status, error = "failed", "Could not persist the local-model transcript."
            self._emit(c.TurnFinished, status=status, error=error, text=final_text,
                       usage=c.TokenUsage(input=total_in, output=total_out, cost_usd=0.0,
                                          context_tokens=last_in if last_in else None))
            if self.state not in ("closing", "closed"):
                self.state = "idle"
                self._emit(c.SessionIdle)

    async def interrupt(self, grace_s=10):
        if self._task and not self._task.done():
            self._task.cancel()
            await self._task

    async def close(self, grace_s=5):
        if self.state == "closed":
            return
        self.state = "closing"
        await self.interrupt(grace_s)
        self.state = "closed"
        self._emit(c.SessionClosed, reason="closed", exit_code=0)

    async def update(self, *, model=None, effort=None, permission_mode=None):
        candidate = dataclasses.replace(self.spec, model=model or self.spec.model,
                    effort=effort or self.spec.effort,
                    permissions=dataclasses.replace(self.spec.permissions, mode=permission_mode or self.spec.permissions.mode))
        report = support.check(candidate)
        self.spec = candidate
        return report

    async def stop_run(self, run_id):
        raise c.RuntimeFailure("unsupported", "The local runtime has no subagents.")

    async def send_to_run(self, run_id, msg):
        raise c.RuntimeFailure("unsupported", "The local runtime has no subagents.")


class LocalRuntime:
    name = "local"
    contract_version = c.CONTRACT_VERSION

    def features(self):
        return support.features()

    def check(self, spec):
        return support.check(spec)

    async def describe(self):
        status = await config.discover()
        if not status["health"]["usable"]:
            raise c.RuntimeFailure("protocol", status["health"]["why_not"] or "Local model unavailable.")
        return c.RuntimeInfo(cli_path=None, cli_version=VERSION, logged_in=True, account="Local model server")

    async def models(self):
        status = await config.discover()
        if not status["health"]["usable"]:
            raise c.RuntimeFailure("protocol", status["health"]["why_not"] or "Local model unavailable.")
        return [c.ModelInfo(id=row["id"], name=row.get("name") or row["id"], takes_effort=False,
                            is_default=False, family=None,
                            description="Runs on your local OpenAI-compatible model server.")
                for row in status["models"]]

    async def open(self, spec, host, *, session_id):
        support.check(spec)
        status = await config.discover()
        if not status["health"]["usable"]:
            raise c.RuntimeFailure("protocol", status["health"]["why_not"] or "Local model unavailable.")
        if spec.model and spec.model not in {m["id"] for m in status["models"]}:
            raise c.RuntimeFailure("spec_refused", "The selected model is not loaded on the local server.")
        settings = {**config.read_config(), "model": status["model"]}
        return LocalSession(spec, host, session_id, settings)

    async def usage(self):
        return c.UsageSnapshot(account="Local model server", plan="Local", source="measured")

    async def list_sessions(self, *, cwd=None, limit=50):
        root = quirq_state_dir() / "local-model" / "sessions"
        found = []
        for path in sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            doc = _load(path.stem)
            if cwd is None or doc.get("cwd") == cwd:
                found.append(c.SessionInfo(native_id=path.stem, cwd=doc.get("cwd"), updated_at=doc.get("updated_at")))
            if len(found) >= limit:
                break
        return found

    async def read_session(self, native_id, *, after=None, limit=50):
        rows = _load(native_id)["messages"]
        try:
            start = int(after or 0)
            if start < 0 or start > len(rows):
                raise ValueError()
        except ValueError:
            raise c.RuntimeFailure("protocol", "Invalid transcript cursor.") from None
        selected = rows[start:start + max(1, min(limit, 200))]
        items = tuple(c.TranscriptItem(id=str(start + i), type="input" if row["role"] == "user" else
                        "tool_result" if row["role"] == "tool" else "text", text=row.get("content") or "")
                      for i, row in enumerate(selected))
        end = start + len(selected)
        return c.TranscriptPage(items=items, next=str(end) if end < len(rows) else None)

    async def list_runs(self, native_id):
        return []

    async def read_run(self, native_id, run_id, *, after=None, limit=50):
        raise c.RuntimeFailure("session_not_found", "The local runtime has no subagent transcript.")


_runtime = LocalRuntime()


def runtime():
    return _runtime
