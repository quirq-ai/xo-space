"""OpenCode's session: the gate's calls decided by mode, and its permission requests answered."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode.runtime import screen, session as session_module
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from services.cowork_agent.adapters.opencode.runtime.session import OpencodeSession, elicit, steer
from services.cowork_agent.storm.review.tiers import OTHER, Assessment, Part, Tier
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import acp
from tests.test_acp_session import FakeCli

COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:1/mcp", auto_approve=True)
ALLOW = c.PermissionDecision(allow=True)
EDIT = {"filePath": "a.py", "oldString": "a", "newString": "b"}
NOT_UNASKED = [("shell", {"command": "git push --force origin main"}), ("shell", {"command": 'eval "$X"'}),
               ("read", {"filePath": ".env"}), ("write", {"filePath": ".git/hooks/pre-commit", "content": "x"})]


class Dialect:
    tool_kinds: dict = {}
    internal_tools: frozenset = frozenset()
    steer = staticmethod(steer)

    def requests(self):
        return {"elicitation/create": elicit}

    def tool_name(self, data):
        return None

    def invoked(self, tool, args):
        return tool, args


def effort_option(*values):
    return {"id": "effort", "type": "select", "currentValue": values[0], "options": [{"value": v, "name": v} for v in values]}


class OpencodeCli(FakeCli):
    def __init__(self, *, steering=None, options=()):
        super().__init__()
        self.steering = steering or {"outcome": "injected"}
        self.options = list(options)
        self.wire: list[dict] = []

    async def write(self, data):
        await super().write(data)
        msg = self.sent[-1]
        method = msg.get("method")
        if method == "session/cancel":
            self.finish()
        if method in ("_session/steering", "session/set_config_option", "session/delete"):
            self.wire.append(msg)
            self.reply(msg["id"], self.steering if method == "_session/steering" else {"configOptions": self.options})


class Guard:
    def __init__(self, *, up=True):
        self.up = up
        self.sent: list[dict] = []

    @property
    def alive(self):
        return self.up

    async def send(self, message):
        self.sent.append(message)
        return self.up

    async def close(self):
        pass


def child_update(child, status=None, *, type="status", parent="native-1", depth=1, title="Explorer", update=None):
    return {"method": "opencode/session/child_update", "params": {
        "rootSessionId": "native-1", "childSessionId": child, "parentSessionId": parent, "depth": depth,
        "title": title, "type": type, "status": status, "update": update}}


def execution(kind, **properties):
    return {"op": "event", "type": f"session.execution.{kind}", "properties": {"sessionID": "native-1", **properties}}


def job(status, *, kind="shell", id="job_1"):
    return {"op": "event", "type": "experimental.job.updated", "properties": {"info": {"id": id, "kind": kind, "status": status}}}


def evaluate(tool, input, *, call="c1"):
    return {"op": "evaluate", "id": 1, "session": "native-1", "call": call, "action": tool, "resources": [],
            "tool": tool, "input": input, "effect": "ask"}


def asked(call, required):
    return {"op": "asked", "call": call, "required": required}


def selected(reply):
    return reply["result"]["outcome"].get("optionId")


class OpencodeSessionTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, mode, *, decide=None, guard=None, cli=None, answers=None, persist=True, spec_args=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cli = cli or FakeCli()
        host = ScriptedHost(decide=decide or (lambda req: ALLOW), answers=answers or {})
        spec = c.SessionSpec(cwd=folder.name, permissions=c.PermissionPolicy(mode=mode), mcp_servers=(COMMS,),
                             persist=persist, **(spec_args or {}))
        session = OpencodeSession("cse_1", spec, host, None, cli, guard=guard, dialect=Dialect())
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

    async def test_auto_xo_a_delete_in_another_folder_asks_and_shows_the_folder(self):
        _cli, host, session = await self.make("auto_reviewed", decide=lambda req: c.PermissionDecision(allow=False, message="no"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        await session.tool_hook(evaluate("shell", {"command": "rm -rf src", "workdir": other.name}))
        self.assertEqual([(r.cwd, r.summary) for r in host.permission_requests],
                         [(other.name, f"run `rm -rf src` in `{other.name}`")])

    async def test_auto_xo_an_external_directory_call_asks(self):
        _cli, host, session = await self.make("auto_reviewed", decide=lambda req: c.PermissionDecision(allow=False, message="no"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        msg = {**evaluate("shell", {"command": "rm -rf src", "workdir": other.name}), "action": "external_directory",
               "resources": [other.name + "/*"]}
        self.assertEqual(await session.tool_hook(msg), {"effect": "deny", "message": "no"})
        self.assertEqual(host.permission_requests[0].paths, (other.name + "/*",))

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


class OpencodeControlTests(unittest.IsolatedAsyncioTestCase):
    make = OpencodeSessionTests.make

    def elicitation(self, properties):
        return {"mode": "form", "sessionId": "native-1", "toolCallId": "call_1", "message": "Questions",
                "requestedSchema": {"type": "object", "properties": properties, "required": []}}

    async def test_elicitation_becomes_a_question(self):
        cli = OpencodeCli()
        _cli, host, _session = await self.make("ask", cli=cli, answers={"q0": "Beta (Recommended)", "q1_custom": "my own"})
        pick = {"type": "string", "title": "Pick", "description": "Pick one?", "oneOf": [
            {"const": "alpha", "title": "Alpha", "description": "a"},
            {"const": "beta", "title": "Beta (Recommended)", "description": "b"}]}
        reply = await asyncio.wait_for(cli.request("elicitation/create", self.elicitation({
            "q0": pick, "q0_custom": {"type": "string", "title": "Pick (other)"},
            "q1_custom": {"type": "string", "title": "Name", "description": "Your name?"}})), 5)
        self.assertEqual(reply["result"], {"action": "accept", "content": {"q0": "beta", "q1_custom": "my own"}})
        first, second = host.questions[0].questions
        self.assertEqual((first["id"], first["header"], first["question"], first["multi"], first["secret"]),
                         ("q0", "Pick", "Pick one?", False, False))
        self.assertEqual([o["label"] for o in first["options"]], ["Alpha", "Beta"])
        self.assertEqual((second["id"], second["question"], second["options"]), ("q1_custom", "Your name?", []))

    async def test_elicitation_typed_text_and_no_answer(self):
        cli = OpencodeCli()
        _cli, _host, _session = await self.make("ask", cli=cli, answers={"q0": "something else"})
        pick = {"type": "string", "title": "Pick", "oneOf": [{"const": "alpha", "title": "Alpha"}]}
        schema = self.elicitation({"q0": pick, "q0_custom": {"type": "string", "title": "Pick (other)"}})
        reply = await asyncio.wait_for(cli.request("elicitation/create", schema), 5)
        self.assertEqual(reply["result"], {"action": "accept", "content": {"q0_custom": "something else"}})
        _cli, _host, _session = await self.make("ask", cli=(cli := OpencodeCli()), answers={})
        reply = await asyncio.wait_for(cli.request("elicitation/create", schema), 5)
        self.assertEqual(reply["result"], {"action": "cancel"})

    async def test_steer_injects(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        self.assertTrue(await steer(session, "faster"))
        self.assertEqual(cli.wire[-1]["params"], {"sessionId": "native-1", "prompt": [{"type": "text", "text": "faster"}]})
        cli.steering = {"outcome": "queued"}
        self.assertFalse(await steer(session, "again"))

    async def test_update_uses_set_config_option(self):
        cli = OpencodeCli(options=[effort_option("low", "medium", "high")])
        _cli, _host, session = await self.make("ask", cli=cli)
        report = await session.update(model="fake/m2", effort="xhigh")
        self.assertEqual([m["params"] for m in cli.wire], [
            {"sessionId": "native-1", "configId": "model", "value": "fake/m2"},
            {"sessionId": "native-1", "configId": "effort", "value": "high"}])
        self.assertEqual([(i.feature, i.support) for i in report.items], [("update.model", "native"), ("update.effort", "native")])
        self.assertEqual((session.spec.model, session.spec.effort), ("fake/m2", "high"))

    async def test_update_effort_below_every_offer_is_ignored(self):
        cli = OpencodeCli(options=[effort_option("medium", "high")])
        _cli, _host, session = await self.make("ask", cli=cli, spec_args={"model": "fake/m1"})
        await session.update(model="fake/m1")
        cli.wire.clear()
        report = await session.update(effort="low")
        self.assertEqual(cli.wire, [])
        self.assertEqual([(i.feature, i.support) for i in report.items], [("update.effort", "ignored")])
        self.assertIsNone(session.spec.effort)
        notice = [e async for e in self.drain(session) if isinstance(e, c.Notice)]
        self.assertEqual([n.code for n in notice], ["effort_unsupported"])
        self.assertIn("fake/m1", notice[0].message)

    async def drain(self, session):
        await session.close(1)
        async for event in session.events():
            yield event

    async def test_ephemeral_close_deletes(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli(), persist=False)
        await session.close(1)
        self.assertEqual([m["params"] for m in cli.wire if m["method"] == "session/delete"], [{"sessionId": "native-1"}])

    async def test_persistent_close_keeps_the_session(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        await session.close(1)
        self.assertEqual([m for m in cli.wire if m["method"] == "session/delete"], [])


class OpencodeRunTests(unittest.IsolatedAsyncioTestCase):
    async def make(self, *args, **kwargs):
        made = await OpencodeSessionTests.make(self, *args, **kwargs)
        await self.settle()           # the prompt reaches the CLI before a test finishes it
        return made

    async def settle(self):
        for _ in range(30):
            await asyncio.sleep(0)

    async def after_settle_window(self):
        await asyncio.sleep(session_module.INJECTED_SETTLE_S * 3)

    def setUp(self):
        patch = mock.patch.object(session_module, "INJECTED_SETTLE_S", 0.02)
        patch.start()
        self.addCleanup(patch.stop)

    def seen(self, session, *kinds):
        out = []
        while not session._events.empty():
            out.append(session._events.get_nowait())
        return [e for e in out if isinstance(e, kinds)] if kinds else out

    async def child(self, cli, name="ses_child", **kwargs):
        cli.push(child_update(name, "running", **kwargs))
        await self.settle()

    async def idle_session(self, mode="ask", **kwargs):
        cli, host, session = await self.make(mode, cli=OpencodeCli(), **kwargs)
        cli.finish()
        await self.settle()
        self.seen(session)
        return cli, host, session

    async def test_child_updates_are_runs(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        cli.push(child_update("ses_child", "created", title="Explorer"))
        cli.push(child_update("ses_child", "running"))
        cli.push(child_update("ses_child", type="update", update={"sessionUpdate": "tool_call", "title": "ls"}))
        cli.push(child_update("ses_child", type="update", update={"sessionUpdate": "agent_message_chunk", "content": {"text": "x"}}))
        cli.push(child_update("ses_grand", "running", parent="ses_child", depth=2, title=None))
        cli.push({**child_update("ses_other", "running"), "params": {**child_update("ses_other", "running")["params"], "rootSessionId": "x"}})
        cli.push(child_update("ses_child", "completed"))
        cli.push(child_update("ses_grand", "failed", parent="ses_child"))
        await self.settle()
        runs = self.seen(session, c.RunStarted, c.RunProgress, c.RunFinished)
        self.assertEqual([(type(e).__name__, e.run) for e in runs], [
            ("RunStarted", "ses_child"), ("RunProgress", "ses_child"), ("RunProgress", "ses_child"),
            ("RunStarted", "ses_grand"), ("RunProgress", "ses_grand"), ("RunFinished", "ses_child"), ("RunFinished", "ses_grand")])
        started, progress, tool, grand_started = runs[0], runs[1], runs[2], runs[3]
        self.assertEqual((started.info.title, started.info.parent_run_id, started.info.kind, started.info.background, started.info.depth),
                         ("Explorer", None, "subagent", True, 1))
        self.assertEqual((progress.background, progress.tool_calls), (True, 0))
        self.assertEqual((tool.last_tool, tool.tool_calls), ("ls", 1))
        self.assertEqual((grand_started.info.parent_run_id, grand_started.info.title, grand_started.info.depth), ("ses_child", "Sub-agent", 2))
        self.assertEqual([e.status for e in runs[5:]], ["completed", "failed"])

    async def test_a_malformed_child_update_is_skipped_and_the_session_lives(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        cli.push(child_update("ses_a", ["running"], title=7, depth="deep", parent={"x": 1}))
        cli.push(child_update("ses_a", {"x": 1}))
        cli.push(child_update("ses_a", type="update", update={"sessionUpdate": "tool_call", "title": {"x": 1}}))
        cli.push(child_update("ses_a", "completed"))
        await self.settle()
        runs = self.seen(session, c.RunStarted, c.RunProgress, c.RunFinished)
        self.assertEqual([type(e).__name__ for e in runs], ["RunStarted", "RunProgress", "RunFinished"])
        self.assertEqual((runs[0].info.title, runs[0].info.depth, runs[0].info.parent_run_id), ("Sub-agent", 1, None))
        self.assertIsNone(runs[1].last_tool)
        self.assertNotEqual(session.state, "closed")

    async def test_a_child_update_whose_params_are_not_a_dict_is_skipped(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        for params in (None, ["x"], "s"):
            cli.push({"method": "opencode/session/child_update", "params": params})
        cli.push(child_update("ses_a", "running"))
        await self.settle()
        self.assertEqual([type(e).__name__ for e in self.seen(session, c.RunStarted)], ["RunStarted"])
        self.assertNotEqual(session.state, "closed")

    async def test_injected_turn(self):
        cli, _host, session = await self.idle_session()
        await session.tool_hook(execution("succeeded"))
        self.assertEqual(self.seen(session), [])
        await session.tool_hook(execution("started"))
        cli.update({"sessionUpdate": "agent_message_chunk", "content": {"text": "child-done"}})
        await self.settle()
        self.assertEqual(session.state, "running")
        await session.tool_hook(execution("succeeded"))
        await self.after_settle_window()
        events = self.seen(session)
        self.assertEqual([type(e).__name__ for e in events], ["TurnStarted", "TextDelta", "TextDone", "TurnFinished", "SessionIdle"])
        self.assertEqual(events[0].origin, "injected")
        self.assertEqual((events[3].status, events[3].text), ("completed", "child-done"))
        self.assertEqual(session.state, "idle")

    async def test_injected_turn_ends_failed_or_interrupted(self):
        for ending, extra, status in (("failed", {"error": {"message": "boom"}}, "failed"), ("interrupted", {}, "interrupted")):
            with self.subTest(ending=ending):
                _cli, _host, session = await self.idle_session()
                await session.tool_hook(execution("started"))
                await session.tool_hook(execution("started"))
                await session.tool_hook(execution(ending, **extra))
                await self.after_settle_window()
                finished = self.seen(session, c.TurnFinished)
                self.assertEqual([e.status for e in finished], [status])
                self.assertEqual(finished[0].error, "boom" if ending == "failed" else None)
                self.assertEqual(session.state, "idle")

    async def test_a_persons_turn_ignores_execution_events(self):
        _cli, _host, session = await self.make("ask", cli=OpencodeCli())
        self.seen(session)
        await session.tool_hook(execution("started"))
        await session.tool_hook(execution("succeeded"))
        await self.settle()
        self.assertEqual(self.seen(session), [])
        self.assertEqual(session.state, "running")

    async def test_child_review_after_root_turn_ended(self):
        _cli, host, session = await self.idle_session()
        await self.child(_cli)
        reply = await asyncio.wait_for(session.tool_hook({**evaluate("shell", {"command": "ls"}), "session": "ses_child"}), 5)
        self.assertEqual(reply, {"effect": "allow"})
        self.assertEqual([r.run for r in host.permission_requests], ["ses_child"])
        self.assertEqual(session.state, "idle")

    async def test_a_chunk_just_after_the_end_event_is_in_the_turn(self):
        cli, _host, session = await self.idle_session()
        await session.tool_hook(execution("started"))
        await session.tool_hook(execution("succeeded"))
        cli.update({"sessionUpdate": "agent_message_chunk", "content": {"text": "late"}})
        await self.after_settle_window()
        self.assertEqual([e.text for e in self.seen(session, c.TextDone)], ["late"])

    async def test_a_child_review_before_its_first_update_leaves_the_session_idle(self):
        _cli, host, session = await self.idle_session()
        reply = await asyncio.wait_for(session.tool_hook({**evaluate("shell", {"command": "ls"}), "session": "ses_early"}), 5)
        self.assertEqual(reply, {"effect": "allow"})
        self.assertEqual([r.run for r in host.permission_requests], ["ses_early"])
        self.assertEqual(session.state, "idle")

    async def test_a_root_review_while_idle_leaves_the_session_idle(self):
        _cli, host, session = await self.idle_session()
        await session.tool_hook(evaluate("shell", {"command": "ls"}))
        self.assertEqual([r.run for r in host.permission_requests], [None])
        self.assertEqual(session.state, "idle")

    async def test_interrupt_survives_a_child_finishing_meanwhile(self):
        cli = OpencodeCli()

        class Finishing(Guard):
            async def send(self, message):
                if message["session"] == "ses_child":
                    cli.push(child_update("ses_two", "completed"))
                    for _ in range(30):
                        await asyncio.sleep(0)
                return await super().send(message)

        _cli, _host, session = await self.make("ask", cli=cli, guard=Finishing())
        await self.child(cli)
        await self.child(cli, "ses_two")
        await session.interrupt(1)
        self.assertEqual([m["method"] for m in cli.sent if m.get("method") == "session/cancel"], ["session/cancel"])

    async def test_interrupt_withdraws_a_childs_review(self):
        async def wait(req):
            await asyncio.Event().wait()
        cli, _host, session = await self.make("ask", cli=OpencodeCli(), decide=wait, guard=Guard())
        cli.finish()
        await self.child(cli)
        waiting = asyncio.ensure_future(session.tool_hook({**evaluate("shell", {"command": "ls"}), "session": "ses_child"}))
        await self.settle()
        await session.interrupt(1)
        self.assertEqual(await asyncio.wait_for(waiting, 5), {"effect": "deny", "message": session_module.STOPPED})
        cli.push(child_update("ses_child", "cancelled"))
        await self.settle()
        self.assertEqual([e.status for e in self.seen(session, c.RunFinished)], ["stopped"])

    async def test_child_finishing_withdraws_its_review(self):
        async def wait(req):
            await asyncio.Event().wait()
        cli, host, session = await self.make("ask", cli=OpencodeCli(), decide=wait)
        cli.finish()
        await self.child(cli)
        waiting = asyncio.ensure_future(session.tool_hook({**evaluate("shell", {"command": "ls"}), "session": "ses_child"}))
        await self.settle()
        self.assertEqual(len(host.permission_requests), 1)
        cli.push(child_update("ses_child", "completed"))
        self.assertEqual(await asyncio.wait_for(waiting, 5), {"effect": "deny", "message": session_module.STOPPED})
        self.assertEqual(session.state, "idle")

    async def test_a_childs_acp_permission_reaches_the_person(self):
        cli, host, session = await self.idle_session()
        await self.child(cli)
        waiting = asyncio.ensure_future(cli.request("session/request_permission", acp.permission("p1", sid="ses_child")))
        reply = await asyncio.wait_for(waiting, 5)
        self.assertEqual(selected(reply), "once")
        self.assertEqual([r.run for r in host.permission_requests], ["ses_child"])

    async def test_idle_waits_for_background_runs(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        await self.child(cli)
        cli.finish()
        await self.settle()
        self.assertEqual(self.seen(session, c.SessionIdle), [])
        cli.push(child_update("ses_child", "completed"))
        await self.settle()
        self.assertEqual([type(e).__name__ for e in self.seen(session, c.RunFinished, c.SessionIdle)], ["RunFinished", "SessionIdle"])

    async def test_idle_waits_for_background_shells(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        await session.tool_hook(job("running"))
        await session.tool_hook(job("running", kind="subagent", id="job_2"))
        await session.tool_hook(job("running", id=None))
        cli.finish()
        await self.settle()
        self.assertEqual(self.seen(session, c.SessionIdle, c.RunStarted), [])
        await session.tool_hook(job("completed"))
        self.assertEqual(len(self.seen(session, c.SessionIdle)), 1)

    async def test_idle_is_not_repeated_after_a_run_that_ended_before_the_turn(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli())
        await self.child(cli)
        cli.push(child_update("ses_child", "completed"))
        cli.finish()
        await self.settle()
        self.assertEqual(len(self.seen(session, c.SessionIdle)), 1)

    async def test_interrupt_stops_background_runs(self):
        guard = Guard()
        cli, _host, session = await self.idle_session(guard=guard)
        await self.child(cli)
        await self.child(cli, "ses_two")
        await session.interrupt(1)
        self.assertEqual(guard.sent, [{"op": "interrupt", "session": "ses_child"}, {"op": "interrupt", "session": "ses_two"}])
        _cli, _host, bare = await self.idle_session()
        await bare.interrupt(1)

    async def test_stop_run(self):
        guard = Guard()
        cli, _host, session = await self.idle_session(guard=guard)
        await self.child(cli)
        await session.stop_run("ses_child")
        self.assertEqual(guard.sent, [{"op": "interrupt", "session": "ses_child"}])
        cli.push(child_update("ses_child", "completed"))
        await self.settle()
        self.assertEqual([e.status for e in self.seen(session, c.RunFinished)], ["stopped"])
        with self.assertRaises(c.RuntimeFailure) as raised:
            await session.stop_run("ses_child")
        self.assertEqual(raised.exception.code, "session_not_found")

    async def test_stop_run_with_the_gate_down(self):
        cli, _host, session = await self.idle_session(guard=Guard(up=False))
        await self.child(cli)
        with self.assertRaises(c.RuntimeFailure) as raised:
            await session.stop_run("ses_child")
        self.assertEqual(raised.exception.code, "protocol")

    async def test_prompt_refused_after_gate_drop(self):
        cli, _host, session = await self.make("ask", cli=OpencodeCli(), guard=Guard(up=False))
        await self.settle()
        finished = self.seen(session, c.TurnFinished)
        self.assertEqual([(e.status, e.error) for e in finished], [("failed", session_module.UNLOADED)])
        self.assertNotIn("session/prompt", [m.get("method") for m in cli.sent])
        self.assertEqual(session.state, "idle")

    async def test_ephemeral_close_deletes_children_first_once(self):
        cli, _host, session = await self.idle_session(persist=False)
        await self.child(cli)
        await self.child(cli, "ses_two")
        await asyncio.gather(session.close(1), session.close(1))
        self.assertEqual([m["params"]["sessionId"] for m in cli.wire if m["method"] == "session/delete"],
                         ["ses_child", "ses_two", "native-1"])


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
