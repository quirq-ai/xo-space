from __future__ import annotations

import asyncio
from unittest.mock import patch

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.claude_code.runtime import ClaudeRuntime, command
from services.cowork_agent.storm.engine import session as host_session
from tests.fakes import claude
from tests.storm_engine_kit import AGENT, SID, message
from tests.storm_review_kit import ReviewTestCase


class PermissionModeTests(ReviewTestCase):
    async def start_request(self, mode: c.PermissionMode, *, allowed: bool):
        self.enterContext(patch.dict(command.MODES, {"auto_reviewed": "auto"}))
        args = {"command": "echo test > .mcp.json"}
        answer = "allow" if allowed else "deny"
        self.kit.scenario([
            *claude.initialize(mode=command.MODES[mode]), claude.user_message(), claude.init(SID),
            claude.tool_call(SID, "t1", "Bash", args), claude.can_use_tool("p1", "Bash", args, tool_use_id="t1"),
            claude.permission_answer("p1", answer), claude.tool_result(SID, "t1", answer, is_error=not allowed),
            *claude.text_turn(SID, "done"), claude.idle(SID),
        ])
        engine = await self.boot()
        sid = await self.kit.session(permissions=c.PermissionPolicy(mode=mode))
        await engine.deliver(sid, message(1))
        return engine, sid

    async def opened_item(self, sid: str) -> dict:
        recorder = self.kit.recorder
        await recorder.wait(lambda: recorder.of("review.opened", sid) or recorder.of("turn.finished", sid))
        self.assertTrue(recorder.of("review.opened", sid), "The host answered before opening a review item")
        return await self.item(session_id=sid)

    async def assert_skips_policy(self, mode: c.PermissionMode) -> None:
        with patch.object(host_session, "decide", side_effect=AssertionError("XO policy ran")) as policy:
            _, sid = await self.start_request(mode, allowed=True)
            item = await self.opened_item(sid)
            decision = await self.decide(item["id"], decision="allow")
            self.assertEqual(decision.status_code, 200, decision.text)
            await self.kit.recorder.seen("turn.finished", session_id=sid)
            self.assertEqual(self.answers("p1")[0]["behavior"], "allow")
            policy.assert_not_called()

    async def test_auto_request_skips_policy(self) -> None:
        await self.assert_skips_policy("auto")

    async def test_auto_request_item_has_plain_options(self) -> None:
        _, sid = await self.start_request("auto", allowed=False)
        item = await self.opened_item(sid)
        self.assertEqual([option["id"] for option in item["options"]], ["once", "deny"])
        self.assertIsNone(item["risk"])
        self.assertEqual(item["risk_reasons"], [])
        decision = await self.decide(item["id"], decision="deny")
        self.assertEqual(decision.status_code, 200, decision.text)
        await self.kit.recorder.seen("turn.finished", session_id=sid)

    async def test_bypass_request_skips_policy(self) -> None:
        await self.assert_skips_policy("bypass")

    async def assert_policy_denied(self, sid: str) -> None:
        await self.kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(self.kit.recorder.of("review.opened", sid), [])
        answer, = self.answers("p1")
        self.assertEqual(answer["behavior"], "deny")
        self.assertIn(".mcp.json", answer["message"])

    async def test_auto_reviewed_uses_policy(self) -> None:
        _, sid = await self.start_request("auto_reviewed", allowed=False)
        await self.assert_policy_denied(sid)

    async def test_mid_turn_change_keeps_the_turns_policy(self) -> None:
        asking = asyncio.Event()
        updated = asyncio.Event()
        original = host_session.EngineHost.decide_permission

        async def after_update(host, request):
            asking.set()
            await updated.wait()
            return await original(host, request)

        with patch.object(host_session.EngineHost, "decide_permission", after_update):
            engine, sid = await self.start_request("auto_reviewed", allowed=False)
            await asyncio.wait_for(asking.wait(), 15)
            await engine.update(sid, permission_mode="auto")
            updated.set()
            await self.assert_policy_denied(sid)

    async def test_permission_during_open_uses_the_opened_mode(self) -> None:
        kit = self.kit
        decisions = []

        class RequestsDuringOpen(ClaudeRuntime):
            async def open(self, spec, host, *, session_id):
                command = "echo test > notes.txt"
                request = c.PermissionRequest(request_id="p1", run=None, call_id=None, tool="Bash", kind="command",
                                              summary="Write notes", input={"command": command}, cwd=spec.cwd,
                                              command=command)
                decisions.append(await host.decide_permission(request))
                return await super().open(spec, host, session_id=session_id)

        kit.scenario([*claude.initialize(mode="dontAsk"), claude.user_message(), claude.init(SID),
                      *claude.text_turn(SID, "done"), claude.idle(SID)])
        engine = await kit.boot_with(RequestsDuringOpen(claude_home=kit.home / ".claude"), desk=self.queue)
        await self.queue.start(engine)
        sid = await engine.create_session(
            c.SessionSpec(cwd=str(kit.work), orchestration="coordinator",
                          permissions=c.PermissionPolicy(mode="deny_unasked")),
            agent=AGENT, role="project-coordinator", preset="project-coordinator")
        await engine.deliver(sid, message(1))
        await kit.recorder.wait(lambda: kit.recorder.of("turn.finished", sid) or kit.recorder.of("review.opened", sid))

        self.assertEqual(kit.recorder.of("review.opened", sid), [])
        decision, = decisions
        self.assertFalse(decision.allow)
        self.assertIn("A coordinator only reads", decision.message)
