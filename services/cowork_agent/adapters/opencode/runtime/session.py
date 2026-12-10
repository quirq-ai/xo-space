"""OpenCode over ACP: the gate's calls decided here, and its permission requests answered by mode."""

from __future__ import annotations

import asyncio
from typing import Any

from services.cowork_agent.acp.session import AcpSession
from services.cowork_agent.adapters import contract as c

from . import screen, tools

ASKED_WAIT_S = 1.0
STOPPED = "The turn was stopped"
UNLOADED = "OpenCode unloaded XO's plugin, so XO can no longer review its calls. Start a new session."
EXIT_GRACE_S = 0.5
OWN_MODES = ("auto", "bypass")


def _allow() -> dict[str, Any]:
    return {"effect": "allow"}


class OpencodeSession(AcpSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._gate_allowed: set[str] = set()
        self._required: dict[str, bool] = {}
        self._asked: dict[str, asyncio.Event] = {}
        self._closer: asyncio.Task | None = None

    async def tool_hook(self, msg):
        op = msg.get("op") if isinstance(msg, dict) else None
        if op == "evaluate":
            return await self._evaluate(msg)
        if op == "asked":
            self._note_asked(msg)
        elif op == "gate_lost":
            await self._gate_lost()
        return None

    def _note_asked(self, msg):
        if self.spec.permissions.mode not in OWN_MODES:
            return
        call = msg.get("call")
        if not isinstance(call, str):
            return
        self._required[call] = bool(msg.get("required"))
        self._asked.setdefault(call, asyncio.Event()).set()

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
        req = tools.request(msg, root=self.native_id, cwd=self.spec.cwd,
                            servers=[server.name for server in self.spec.mcp_servers])
        if self._trusted(req) or await self._screened(req, msg):
            return _allow()
        decision = await self._decide(req)
        if decision is None:
            return {"effect": "deny", "message": STOPPED}
        if decision.allow and not decision.updated_input and not decision.stop_turn:
            return _allow()
        return {"effect": "deny", **({"message": decision.message} if decision.message else {})}

    def _trusted(self, req):
        if req.kind == "ask":
            return True              # the question itself reaches the person as an elicitation
        return bool(req.mcp) and any(s.name == req.mcp[0] and s.auto_approve for s in self.spec.mcp_servers)

    async def _screened(self, req, msg):
        # a call XO can't see whole (its input evicted) or a tool it doesn't know always goes to the person
        if self.spec.permissions.mode != "auto_reviewed" or req.kind == "other" or not isinstance(msg.get("input"), dict):
            return False
        return await asyncio.to_thread(screen.runs_unasked, req, cwd=self.spec.cwd, session_id=self.id)

    async def _gate_lost(self):
        # the close runs in a task of its own: the gate cancels the task that delivers this message
        if self._closer is None or self._closer.done():
            self._closer = asyncio.create_task(self._stop_unloaded())

    async def _stop_unloaded(self):
        # a process that exited takes its plugin with it: that is its own close, not an unloading
        await asyncio.wait({self._watcher}, timeout=EXIT_GRACE_S)
        if self.state in ("closing", "closed", "failed"):
            return
        self._emit(c.Error, code="spec_refused", message=UNLOADED, fatal=True)
        await self.close()

    async def close(self, grace_s=5):
        closer = self._closer
        if closer is not None and not closer.done() and closer is not asyncio.current_task() \
                and self.state not in ("closing", "closed"):
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
        await super().close(grace_s)

    async def _request(self, method, params):
        if method != "session/request_permission":
            return await super()._request(method, params)
        call = (params.get("toolCall") or {}).get("toolCallId")
        if (isinstance(call, str) and call in self._gate_allowed) or await self._not_required(call):
            return self._option(params, "allow_once")
        return await super()._request(method, params)

    async def _not_required(self, call):
        if self.spec.permissions.mode not in OWN_MODES or not isinstance(call, str):
            return False
        try:
            await asyncio.wait_for(self._asked.setdefault(call, asyncio.Event()).wait(), ASKED_WAIT_S)
        except TimeoutError:
            return False
        finally:
            self._asked.pop(call, None)
        return not self._required.pop(call, True)
