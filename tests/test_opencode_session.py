"""OpenCode's session: the gate's calls decided by mode, and its permission requests answered."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode.runtime import screen, session as session_module
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from services.cowork_agent.adapters.opencode.runtime.session import OpencodeSession
from services.cowork_agent.storm.review.tiers import OTHER, Assessment, Part, Tier
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import acp
from tests.test_acp_session import FakeCli

COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:1/mcp", auto_approve=True)
ALLOW = c.PermissionDecision(allow=True)
EDIT = {"filePath": "a.py", "oldString": "a", "newString": "b"}
NOT_UNASKED = [("shell", {"command": "git push --force origin main"}), ("shell", {"command": 'eval "$X"'}),
               ("read", {"filePath": ".env"}), ("write", {"filePath": ".git/hooks/pre-commit", "content": "x"})]


def evaluate(tool, input, *, call="c1"):
    return {"op": "evaluate", "id": 1, "session": "native-1", "call": call, "action": tool, "resources": [],
            "tool": tool, "input": input, "effect": "ask"}


def asked(call, required):
    return {"op": "asked", "call": call, "required": required}


def selected(reply):
    return reply["result"]["outcome"].get("optionId")


class OpencodeSessionTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, mode, *, decide=None, guard=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cli = FakeCli()
        host = ScriptedHost(decide=decide or (lambda req: ALLOW))
        spec = c.SessionSpec(cwd=folder.name, permissions=c.PermissionPolicy(mode=mode), mcp_servers=(COMMS,))
        session = OpencodeSession("cse_1", spec, host, None, cli, guard=guard)
        self.addAsyncCleanup(session.close, 1)
        await session.start("2.5.0", {}, identity="login")
        await session.send(c.UserInput(text="go"))
        return cli, host, session

    async def permission(self, cli, call="c1"):
        return await asyncio.wait_for(cli.request("session/request_permission", acp.permission(call, sid="native-1")), 5)

    async def closed_events(self, session):
        seen = []
        async with asyncio.timeout(5):
            async for event in session.events():
                seen.append(event)
        return seen

    async def test_auto_answers_once_without_xo(self):
        cli, host, session = await self.make("auto")
        waiting = asyncio.ensure_future(self.permission(cli))
        await session.tool_hook(asked("c1", False))
        self.assertEqual(selected(await waiting), "once")
        self.assertEqual(host.permission_requests, [])

    async def test_auto_required_goes_to_the_person(self):
        cli, host, session = await self.make("auto")
        waiting = asyncio.ensure_future(self.permission(cli))
        await session.tool_hook(asked("c1", True))
        self.assertEqual(selected(await waiting), "once")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_auto_no_asked_event_goes_to_the_person(self):
        with mock.patch.object(session_module, "ASKED_WAIT_S", 0.05):
            cli, host, _session = await self.make("auto")
            self.assertEqual(selected(await self.permission(cli)), "once")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_auto_never_reviews_evaluate(self):
        _cli, host, session = await self.make("auto")
        self.assertEqual(await session.tool_hook(evaluate("shell", {"command": "git push --force"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_comms_server_not_asked(self):
        _cli, host, session = await self.make("ask")
        self.assertEqual(await session.tool_hook(evaluate("xo_comms_post", {"text": "hi"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_auto_xo_notable_edit_runs(self):
        _cli, host, session = await self.make("auto_reviewed")
        self.assertEqual(await session.tool_hook(evaluate("edit", EDIT)), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_auto_xo_a_routine_read_runs(self):
        _cli, host, session = await self.make("auto_reviewed")
        self.assertEqual(await session.tool_hook(evaluate("read", {"filePath": "a.py"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_auto_xo_force_push_asks(self):
        await self.assert_asked(*NOT_UNASKED[0])

    async def test_auto_xo_uncheckable_asks(self):
        await self.assert_asked(*NOT_UNASKED[1])

    async def test_auto_xo_env_read_asks(self):
        await self.assert_asked(*NOT_UNASKED[2])

    async def test_auto_xo_protected_write_denied(self):
        await self.assert_asked(*NOT_UNASKED[3])

    async def assert_asked(self, tool, args):
        _cli, host, session = await self.make("auto_reviewed", decide=lambda req: c.PermissionDecision(allow=False, message="no"))
        self.assertEqual(await session.tool_hook(evaluate(tool, args)), {"effect": "deny", "message": "no"})
        self.assertEqual(len(host.permission_requests), 1)

    async def test_auto_xo_a_call_without_its_input_goes_to_the_person(self):
        _cli, host, session = await self.make("auto_reviewed")
        await session.tool_hook(evaluate("shell", None))
        self.assertEqual(len(host.permission_requests), 1)

    async def test_ask_mode_asks_a_notable_edit(self):
        _cli, host, session = await self.make("ask")
        await session.tool_hook(evaluate("edit", EDIT))
        self.assertEqual([r.kind for r in host.permission_requests], ["edit_file"])

    async def test_the_question_tool_is_allowed_in_ask(self):
        _cli, host, session = await self.make("ask")
        self.assertEqual(await session.tool_hook(evaluate("question", {"questions": []})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_deny_message_reaches_the_model(self):
        _cli, _host, session = await self.make("ask", decide=lambda req: c.PermissionDecision(allow=False, message="not now"))
        self.assertEqual(await session.tool_hook(evaluate("shell", {"command": "ls"})), {"effect": "deny", "message": "not now"})

    async def test_a_call_the_gate_allowed_is_answered_once(self):
        cli, host, session = await self.make("ask")
        await session.tool_hook(evaluate("shell", {"command": "ls"}))
        self.assertEqual(selected(await self.permission(cli)), "once")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_stop_while_held(self):
        async def never(_req):
            await asyncio.Event().wait()

        cli, host, session = await self.make("ask", decide=never)
        verdict = asyncio.ensure_future(session.tool_hook(evaluate("shell", {"command": "ls"})))
        while not host.permission_requests:
            await asyncio.sleep(0)
        cli.finish()
        self.assertEqual(await asyncio.wait_for(verdict, 5), {"effect": "deny", "message": "The turn was stopped"})

    async def test_gate_lost_stops_the_session(self):
        _cli, _host, session = await self.make("ask")
        await session.tool_hook({"op": "gate_lost"})
        errors = [e for e in await self.closed_events(session) if isinstance(e, c.Error)]
        self.assertEqual([e.code for e in errors], ["spec_refused"])
        self.assertIn("unloaded XO's plugin", errors[0].message)
        self.assertEqual(session.state, "closed")

    async def test_close_cancels_a_pending_unload_closer_and_a_second_lost_adds_none(self):
        _cli, _host, session = await self.make("ask")
        await session.tool_hook({"op": "gate_lost"})
        closer = session._closer
        await session.tool_hook({"op": "gate_lost"})
        self.assertIs(session._closer, closer)
        events = asyncio.ensure_future(self.closed_events(session))
        await session.close()
        self.assertTrue(closer.cancelled())
        self.assertEqual(session.state, "closed")
        self.assertEqual([e for e in await events if isinstance(e, c.Error)], [])

    async def test_close_during_the_closers_own_close_lets_it_finish(self):
        _cli, _host, session = await self.make("ask")
        events = asyncio.ensure_future(self.closed_events(session))
        await session.tool_hook({"op": "gate_lost"})
        closer = session._closer
        while session.state != "closing":
            await asyncio.sleep(0)
        await session.close()
        await closer
        self.assertFalse(closer.cancelled())
        self.assertEqual(session.state, "closed")
        self.assertEqual(len([e for e in await events if isinstance(e, c.SessionClosed)]), 1)

    async def test_process_exit_is_not_reported_as_unloaded(self):
        cli, _host, session = await self.make("ask")
        await cli.terminate(0)
        await session.tool_hook({"op": "gate_lost"})
        self.assertEqual([e for e in await self.closed_events(session) if isinstance(e, c.Error)], [])

    async def test_a_search_for_secret_files_asks(self):
        await self.assert_asked("grep", {"pattern": ".", "include": ".env*"})

    async def test_a_search_with_any_glob_asks(self):
        # STORM can't tell what a glob reads, so it flags it as a possible secret read
        await self.assert_asked("grep", {"pattern": "x", "include": "*.py"})

    async def test_a_search_without_a_glob_runs_unasked(self):
        _cli, host, session = await self.make("auto_reviewed")
        self.assertEqual(await session.tool_hook(evaluate("grep", {"pattern": "x"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_a_call_without_an_id_is_never_remembered_as_allowed(self):
        cli, host, session = await self.make("ask")
        await session.tool_hook({**evaluate("shell", {"command": "ls"}), "call": None})
        params = acp.permission("c1", sid="native-1")
        params["toolCall"].pop("toolCallId")
        reply = await asyncio.wait_for(cli.request("session/request_permission", params), 5)
        self.assertEqual(len(host.permission_requests), 2)
        self.assertEqual(selected(reply), "once")

    async def test_gate_lost_with_the_real_gate_closes_the_session(self):
        gate = OpencodeGate()
        cli, _host, session = await self.make("ask", guard=gate)
        await gate.listen(session.tool_hook)
        gate._lose()
        await asyncio.wait_for(self.closed_events(session), 5)
        self.assertEqual(session.state, "closed")
        self.assertTrue(session._closed.is_set())
        self.assertFalse(gate.folder.exists())


class ScreenTests(unittest.TestCase):
    def runs(self, found):
        req = c.PermissionRequest(request_id="r", run=None, call_id="c", tool="shell", kind="command", summary="x",
                                  input={}, cwd="/tmp", command="ls")
        with mock.patch("services.cowork_agent.storm.review.policy.assess", return_value=found):
            return screen.runs_unasked(req, cwd="/tmp", session_id="s")

    def test_nothing_flagged_runs(self):
        self.assertTrue(self.runs(Assessment((Part(Tier.NOTABLE, OTHER),))))

    def test_each_flag_alone_stops_it(self):
        for found in (Assessment((Part(Tier.NOTABLE, OTHER),), refused="x"),
                      Assessment((Part(Tier.NOTABLE, OTHER, unverifiable=True),)),
                      Assessment((Part(Tier.NOTABLE, OTHER, protected=(".git/**",)),)),
                      Assessment((Part(Tier.NOTABLE, OTHER, secret_read=True),)),
                      Assessment((Part(Tier.DESTRUCTIVE, OTHER),))):
            with self.subTest(found=found):
                self.assertFalse(self.runs(found))
