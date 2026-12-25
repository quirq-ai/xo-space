"""OpenCode's session: the gate's calls decided by mode, and its permission requests answered."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode.runtime import session as session_module
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from services.cowork_agent.adapters.opencode.runtime.session import OpencodeSession, elicit, steer
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import acp
from tests.test_acp_session import FakeCli

COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:1/mcp", auto_approve=True)
ALLOW = c.PermissionDecision(allow=True)
EDIT = {"filePath": "a.py", "oldString": "a", "newString": "b"}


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

    def context(self, session, result):
        return None

    def outcome(self, update):
        return None, None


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


def asked(call, required, *, session="native-1", id="per_1"):
    properties = {"sessionID": session, "id": id, "metadata": {"required": required}}
    return {"op": "event", "type": "permission.asked", "properties": {**properties, **({"source": {"id": call}} if call else {})}}


def text_ended(text, kind="text"):
    return {"op": "event", "type": f"session.{kind}.ended", "properties": {"sessionID": "native-1", "length": len(text)}}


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
        await session.tool_hook(asked("c1", False))
        self.assertEqual(selected(await self.permission(cli)), "once")
        self.assertEqual(host.permission_requests, [])

    async def test_auto_required_goes_to_the_person(self):
        cli, host, session = await self.make("auto")
        waiting = asyncio.ensure_future(self.permission(cli))
        await session.tool_hook(asked("c1", True))
        self.assertEqual(selected(await waiting), "once")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_an_ask_waits_for_its_bus_event(self):
        cli, host, session = await self.make("auto")
        waiting = await self.pending(session, self.permission(cli))
        self.assertFalse(waiting.done())
        await session.tool_hook(asked("c1", False))
        self.assertEqual(selected(await waiting), "once")
        self.assertEqual((host.permission_requests, session._asked), ([], {}))

    async def test_a_sub_agents_ask_and_an_ask_with_no_call_are_matched_by_their_acp_ids(self):
        cli, host, session = await self.make("auto")
        await session.tool_hook(asked("c1", False, session="ses_child", id="per_1"))
        await session.tool_hook(asked(None, False, id="per_2"))
        self.assertEqual(selected(await self.permission(cli, "ses_child:c1")), "once")
        self.assertEqual(selected(await self.permission(cli, "per_2")), "once")
        self.assertEqual((host.permission_requests, session._asked), ([], {}))

    async def pending(self, session, request):
        started = asyncio.Event()
        required = session._required

        async def signal(*args, **kwargs):
            started.set()
            return await required(*args, **kwargs)

        with mock.patch.object(session, "_required", signal):
            waiting = asyncio.ensure_future(request)
            await asyncio.wait_for(started.wait(), 5)
            return waiting

    async def test_a_lost_plugin_sends_a_waiting_ask_to_the_person(self):
        cli, host, session = await self.make("auto")
        waiting = await self.pending(session, self.permission(cli))
        await session.tool_hook({"op": "gate_lost"})
        self.assertEqual(selected(await waiting), "once")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_an_ask_the_bus_never_reports_goes_to_the_person(self):
        cli, host, session = await self.make("auto")
        with mock.patch.object(session_module, "ASKED_WAIT_S", 0.05):
            self.assertEqual(selected(await self.permission(cli)), "once")
        self.assertEqual((len(host.permission_requests), session._asked), (1, {}))

    @mock.patch.object(session_module, "ASKED_WAIT_S", 60)
    async def test_a_waiting_ask_is_withdrawn_when_its_turn_ends_or_is_stopped(self):
        for end in ("finish", "interrupt"):
            with self.subTest(end=end):
                cli, host, session = await self.make("auto", cli=OpencodeCli())
                waiting = await self.pending(session, self.permission(cli))
                if end == "finish":
                    cli.finish()
                else:
                    await session.interrupt(1)
                reply = await waiting
                self.assertEqual((reply["result"]["outcome"], host.permission_requests, session._asked),
                                 ({"outcome": "cancelled"}, [], {}))

    @mock.patch.object(session_module, "ASKED_WAIT_S", 60)
    async def test_closing_withdraws_a_waiting_ask_without_asking_the_person(self):
        cli, host, session = await self.make("auto", cli=OpencodeCli(), persist=False)
        waiting = await self.pending(session, self.permission(cli))
        await session.close(1)
        waiting.cancel()
        self.assertEqual((host.permission_requests, session._asked), ([], {}))

    async def test_a_sub_agents_waiting_ask_outlives_the_turn(self):
        cli, host, session = await self.make("auto", cli=OpencodeCli())
        request = cli.request("session/request_permission", acp.permission("ses_child:c1", sid="ses_child"))
        waiting = await self.pending(session, request)
        cli.finish()
        for _ in range(30):
            await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        await session.tool_hook(asked("c1", False, session="ses_child"))
        self.assertEqual(selected(await asyncio.wait_for(waiting, 5)), "once")
        self.assertEqual(host.permission_requests, [])

    async def test_a_calls_state_ends_with_it(self):
        cli, _host, session = await self.make("auto")
        await session.tool_hook(asked("c1", False))
        await session.tool_hook(evaluate("shell", {"command": "ls"}, call="c2"))
        self.assertEqual((set(session._asked), session._gate_allowed), ({"c1", "per_1"}, {"c2"}))
        for call in ("c1", "c2"):
            cli.update({"sessionUpdate": "tool_call_update", "toolCallId": call, "status": "completed"})
        for _ in range(30):
            await asyncio.sleep(0)
        self.assertEqual((session._asked, session._gate_allowed), ({}, set()))

    async def test_a_try_refuses_what_its_agent_denies_before_any_person_or_shortcut(self):
        deny = ("edit", "shell:git push", "subagents", "ask_user", "mcp:xo_comms/post")
        tools = c.ToolPolicy(preset="read_only", deny=deny)
        cli, host, session = await self.make("deny_unasked", spec_args={"tools": tools, "orchestration": "coordinator"})
        for tool, args in (("shell", {"command": "git push --force"}), ("subagent", {"prompt": "x"}),
                           ("question", {"questions": []}), ("xo_comms_post", {"text": "hi"}),
                           ("execute", {"code": "x"})):
            with self.subTest(tool=tool):
                verdict = await session.tool_hook(evaluate(tool, args))
                self.assertEqual(verdict["effect"], "deny")
        self.assertEqual(host.permission_requests, [])
        self.assertEqual((await session.tool_hook(evaluate("shell", {"command": "git status"})))["effect"], "allow")
        self.assertEqual((await session.tool_hook(evaluate("xo_comms_read", {})))["effect"], "allow")
        self.assertEqual(len(host.permission_requests), 1)     # git status went to the person; comms is trusted

    async def test_a_try_without_extra_denies_keeps_code_mode(self):
        tools = c.ToolPolicy(preset="read_only", deny=("edit", "create"))
        _cli, host, session = await self.make("deny_unasked", spec_args={"tools": tools, "orchestration": "coordinator"})
        self.assertEqual((await session.tool_hook(evaluate("execute", {"code": "x"})))["effect"], "allow")
        self.assertEqual(len(host.permission_requests), 1)

    async def test_auto_never_reviews_evaluate(self):
        _cli, host, session = await self.make("auto")
        self.assertEqual(await session.tool_hook(evaluate("shell", {"command": "git push --force"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_comms_server_not_asked(self):
        _cli, host, session = await self.make("ask")
        self.assertEqual(await session.tool_hook(evaluate("xo_comms_post", {"text": "hi"})), {"effect": "allow"})
        self.assertEqual(host.permission_requests, [])

    async def test_a_delete_in_another_folder_asks_and_shows_the_folder(self):
        _cli, host, session = await self.make("ask", decide=lambda req: c.PermissionDecision(allow=False, message="no"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        await session.tool_hook(evaluate("shell", {"command": "rm -rf src", "workdir": other.name}))
        self.assertEqual([(r.cwd, r.summary) for r in host.permission_requests],
                         [(other.name, f"run `rm -rf src` in `{other.name}`")])

    async def test_an_external_directory_call_asks(self):
        _cli, host, session = await self.make("ask", decide=lambda req: c.PermissionDecision(allow=False, message="no"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        msg = {**evaluate("shell", {"command": "rm -rf src", "workdir": other.name}), "action": "external_directory",
               "resources": [other.name + "/*"]}
        self.assertEqual(await session.tool_hook(msg), {"effect": "deny", "message": "no"})
        self.assertEqual(host.permission_requests[0].paths, (other.name + "/*",))

    async def test_a_call_without_its_input_goes_to_the_person(self):
        _cli, host, session = await self.make("ask")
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

    def short_close_deadline(self):
        patch = mock.patch.object(session_module, "CLOSE_GRACE_S", 0.05)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_gate_lost_stops_the_session(self):
        self.short_close_deadline()
        _cli, _host, session = await self.make("ask")
        await session.tool_hook({"op": "gate_lost"})
        errors = [e for e in await self.closed_events(session) if isinstance(e, c.Error)]
        self.assertEqual([e.code for e in errors], ["spec_refused"])
        self.assertIn("unloaded XO's plugin", errors[0].message)
        self.assertEqual(session.state, "closed")

    async def test_the_turn_a_lost_gate_cuts_failed_for_it(self):
        self.short_close_deadline()
        _cli, _host, session = await self.make("ask")
        await session.tool_hook({"op": "gate_lost"})
        ends = [(e.status, e.error) for e in await self.closed_events(session) if isinstance(e, c.TurnFinished)]
        self.assertEqual(ends, [("failed", session_module.UNLOADED)])    # not a close XO chose: nothing runs it again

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
        self.short_close_deadline()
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
        # its turn's exit is a crash, never the plugin unloaded
        self.assertEqual([e.code for e in await self.closed_events(session) if isinstance(e, c.Error)], ["process_died"])

    async def test_an_exit_just_after_the_socket_closed_is_reported_as_that_exit(self):
        cli, _host, session = await self.make("ask")
        await session.tool_hook({"op": "gate_lost"})
        await asyncio.sleep(0.6)
        await cli.terminate(0)
        events = await self.closed_events(session)
        self.assertEqual([e.code for e in events if isinstance(e, c.Error)], ["process_died"])
        self.assertEqual([e.reason for e in events if isinstance(e, c.SessionClosed)], ["ACP process exited"])

    async def test_a_call_without_an_id_is_never_remembered_as_allowed(self):
        cli, host, session = await self.make("ask")
        await session.tool_hook({**evaluate("shell", {"command": "ls"}), "call": None})
        params = acp.permission("c1", sid="native-1")
        params["toolCall"].pop("toolCallId")
        reply = await asyncio.wait_for(cli.request("session/request_permission", params), 5)
        self.assertEqual(len(host.permission_requests), 2)
        self.assertEqual(selected(reply), "once")

    async def test_gate_lost_with_the_real_gate_closes_the_session(self):
        self.short_close_deadline()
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
        cli = OpencodeCli(options=[{"id": "model", "currentValue": "fake/m2"}, effort_option("high", "medium", "low")])
        _cli, _host, session = await self.make("ask", cli=cli)
        report = await session.update(model="fake/m2", effort="high")
        self.assertEqual([m["params"] for m in cli.wire], [
            {"sessionId": "native-1", "configId": "model", "value": "fake/m2"},
            {"sessionId": "native-1", "configId": "effort", "value": "high"}])
        self.assertEqual([(i.feature, i.support) for i in report.items], [("update.model", "native"), ("update.effort", "native")])
        self.assertEqual((session.spec.model, session.spec.effort), ("fake/m2", "high"))

    async def test_live_model_substitution_is_refused(self):
        cli = OpencodeCli(options=[{"id": "model", "currentValue": "fake/m1", "options": [{"value": "fake/m1"}]}])
        _, _, session = await self.make("ask", cli=cli, spec_args={"model": "fake/m1"})
        report = await session.update(model="fake/m2")
        self.assertEqual(report.weakest("update.model").support, "refused")
        self.assertEqual(session.spec.model, "fake/m1")

    async def test_update_effort_refuses_unlisted(self):
        cli = OpencodeCli(options=[{"id": "model", "currentValue": "fake/m1"}, effort_option("low", "high", "max")])
        _cli, _host, session = await self.make("ask", cli=cli, spec_args={"model": "fake/m1"})
        await session.update(model="fake/m1")
        cli.wire.clear()
        report = await session.update(effort="medium")
        self.assertEqual(cli.wire, [])
        self.assertEqual([(i.feature, i.support) for i in report.items], [("update.effort", "refused")])
        self.assertIn("offers low, high, max", report.items[0].note)
        refused, = (await session.update(effort="high")).items
        self.assertEqual(refused.support, "refused")
        self.assertIn("low, high, max", refused.note)
        self.assertIsNone(session.spec.effort)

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

    async def turn_done(self, session):
        await asyncio.wait_for(asyncio.shield(session._task), 5)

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

    async def test_a_turns_input_counts_what_opencode_read_from_cache(self):
        # recorded from OpenCode: its inputTokens is only the fresh input; on 2.5.0 a live turn's 30336 cached
        # tokens left XO's input at 0 before this fix, where opencode.db shows 15470 fresh
        recorded = {"inputTokens": 17418, "outputTokens": 102, "cachedReadTokens": 18432, "totalTokens": 35952}
        for where in ("usage", "_meta"):
            with self.subTest(where=where):
                cli, _host, session = await self.make("auto", cli=OpencodeCli())
                cli.finish({"usage": recorded} if where == "usage" else {"_meta": {"usage": recorded}})
                await self.turn_done(session)
                usage = self.seen(session, c.TurnFinished)[0].usage
                self.assertEqual((usage.input, usage.cache_read, usage.output), (17418, 18432, 102))
        for written in ("cachedWriteTokens", "cacheCreationTokens"):
            with self.subTest(written=written):
                cli, _host, session = await self.make("auto", cli=OpencodeCli())
                cli.finish({"usage": {"inputTokens": 100, "outputTokens": 1, "cachedReadTokens": 50, written: 30}})
                await self.turn_done(session)
                usage = self.seen(session, c.TurnFinished)[0].usage
                self.assertEqual((usage.input, usage.cache_read, usage.cache_write), (100, 50, 30))

    async def test_a_turn_keeps_the_context_size_its_usage_update_gave(self):
        # OpenCode sends usage_update {used, size} after each step; the prompt's totals carry no context size,
        # so the turn's usage keeps the last one (the coordinator's replacement point reads it)
        cli, _host, session = await self.make("auto", cli=OpencodeCli())
        update = {"sessionUpdate": "usage_update", "used": 16639, "size": 40000, "cost": {"amount": 0, "currency": "USD"}}
        cli.push({"method": "session/update", "params": {"sessionId": "native-1", "update": update}})
        await self.settle()
        cli.finish({"usage": {"inputTokens": 100, "outputTokens": 5, "totalTokens": 105}})
        await self.turn_done(session)
        usage = self.seen(session, c.TurnFinished)[0].usage
        self.assertEqual((usage.input, usage.output, usage.context_tokens, usage.context_window), (100, 5, 16639, 40000))

    async def test_a_compaction_is_a_notice_not_an_unknown_update(self):
        sent = [msg for msg in (await self.make("auto", cli=OpencodeCli()))[0].sent if msg.get("method") == "initialize"]
        capabilities = sent[0]["params"]["clientCapabilities"]
        self.assertEqual((capabilities["session"], capabilities["elicitation"]), ({"compaction": {}}, {"form": {}}))
        cli, _host, session = await self.make("auto", cli=OpencodeCli())
        for update in ({"sessionUpdate": "compaction_update", "status": "in_progress"},
                       {"sessionUpdate": "compaction_summary_chunk", "content": {"type": "text", "text": "## Objective"}},
                       {"sessionUpdate": "compaction_update", "status": "completed", "summary": "## Objective"},
                       {"sessionUpdate": "compaction_update", "status": "failed", "error": "model refused"}):
            cli.push({"method": "session/update", "params": {"sessionId": "native-1", "update": update}})
        await self.settle()
        self.assertEqual([(n.code, n.message) for n in self.seen(session, c.Notice)],
                         [("compacted", "The CLI compacted the conversation's context"), ("compaction_failed", "model refused")])

    async def test_a_sub_agents_call_ending_after_its_run_still_drops_its_state(self):
        cli, _host, session = await self.make("auto", cli=OpencodeCli())
        await self.child(cli)
        await session.tool_hook(asked("c1", False, session="ses_child"))
        cli.push(child_update("ses_child", "completed"))
        await self.settle()
        self.assertEqual(set(session._asked), {"ses_child:c1", "ses_child:per_1"})
        cli.push(child_update("ses_child", type="update", update={"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}))
        await self.settle()
        self.assertEqual((session._asked, [e.status for e in self.seen(session, c.RunFinished)]), ({}, ["completed"]))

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
        await session.tool_hook(text_ended("child-done"))
        await session.tool_hook(execution("succeeded"))
        await self.turn_done(session)
        events = self.seen(session)
        self.assertEqual([type(e).__name__ for e in events], ["TurnStarted", "TextDelta", "TextDone", "TurnFinished", "SessionIdle"])
        self.assertEqual(events[0].origin, "injected")
        self.assertEqual((events[3].status, events[3].text), ("completed", "child-done"))
        self.assertEqual(session.state, "idle")

    async def test_an_injected_turn_has_the_tokens_of_its_steps_in_opencodes_database(self):
        with tempfile.TemporaryDirectory() as data, mock.patch.dict("os.environ", {"XDG_DATA_HOME": data}):
            store = Path(data) / "opencode"
            store.mkdir()
            db = sqlite3.connect(store / "opencode.db")
            db.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, data TEXT)")
            def stored(seq, kind, tokens=None):
                data = {"tokens": tokens, "time": {"completed": 1}, "cost": 0.30} if tokens else {}
                db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                           (f"msg_{seq}", session.native_id, kind, seq, json.dumps(data)))
                db.commit()
            _cli, _host, session = await self.idle_session()
            stored(0, "user")
            stored(1, "assistant", {"input": 9, "output": 9, "reasoning": 9, "cache": {"read": 9, "write": 9}})
            stored(2, "idle")
            last_seq = session_module.history.last_seq

            def boundary(*args):
                with self.assertRaises(RuntimeError):
                    asyncio.get_running_loop()
                return last_seq(*args)

            with mock.patch.object(session_module.history, "last_seq", boundary):
                await session.tool_hook(execution("started"))
            stored(3, "assistant", {"input": 264, "output": 453, "reasoning": 195, "cache": {"read": 14848, "write": 0}})
            stored(4, "assistant", {"input": 708, "output": 50, "reasoning": 0, "cache": {"read": 15104, "write": 2}})
            stored(5, "idle")
            await session.tool_hook(execution("succeeded"))
            await self.turn_done(session)
            db.close()
            finished = self.seen(session, c.TurnFinished)
            self.assertEqual(finished[0].usage, c.TokenUsage(input=972, output=503, reasoning=195, cache_read=29952,
                                                              cache_write=2, cost_usd=0.60))

    async def test_injected_turn_ends_failed_or_interrupted(self):
        for ending, extra, status in (("failed", {"error": {"message": "boom"}}, "failed"), ("interrupted", {}, "interrupted")):
            with self.subTest(ending=ending):
                _cli, _host, session = await self.idle_session()
                await session.tool_hook(execution("started"))
                await session.tool_hook(execution("started"))
                await session.tool_hook(execution(ending, **extra))
                await self.turn_done(session)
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

    async def test_the_turn_ends_once_acp_has_streamed_the_text_the_bus_reported(self):
        cli, _host, session = await self.idle_session()
        await session.tool_hook(execution("started"))
        await session.tool_hook(text_ended("ponder", kind="reasoning"))
        await session.tool_hook(text_ended("late"))
        await session.tool_hook(execution("succeeded"))
        cli.update({"sessionUpdate": "agent_thought_chunk", "content": {"text": "ponder"}})
        await self.settle()
        self.assertFalse(session._task.done())
        with mock.patch.object(session_module, "TURN_FLUSH_S", 30):
            cli.update({"sessionUpdate": "agent_message_chunk", "content": {"text": "late"}})
            await self.turn_done(session)
        self.assertEqual([e.text for e in self.seen(session, c.TextDone)], ["late"])

    async def test_text_that_never_streams_ends_the_turn_at_the_bound(self):
        _cli, _host, session = await self.idle_session()
        with mock.patch.object(session_module, "TURN_FLUSH_S", 0.05):
            await session.tool_hook(execution("started"))
            await session.tool_hook(text_ended("lost"))
            await session.tool_hook(execution("succeeded"))
            await self.turn_done(session)
        self.assertEqual([(e.status, e.text) for e in self.seen(session, c.TurnFinished)], [("completed", "")])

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

    async def test_a_scheduled_retry_is_an_api_retry_notice(self):
        # recorded from OpenCode 2.6.3 against a local mock answering 429; null clears it once the next step starts
        retry = {"attempt": 2, "nextRetryAt": "2026-12-18T13:29:56.182Z",
                 "error": {"type": "provider.rate-limit", "status": 429, "message": "Daily token limit reached"}}
        cli, _host, session = await self.make("auto", cli=OpencodeCli())
        for meta in (retry, None):
            cli.update({"sessionUpdate": "session_info_update", "_meta": {session_module.RETRY: meta}})
        cli.update({"sessionUpdate": "session_info_update", "title": "a title"})
        await self.settle()
        notices = self.seen(session, c.Notice)
        self.assertEqual([n.code for n in notices], ["api_retry"])
        self.assertEqual(notices[0].message, "The model's rate limit was reached, trying again")

    async def test_a_turn_without_a_closing_word_is_finished(self):
        # recorded from OpenCode 2.6.7; its history has the turn's steps after the last turn's "idle"
        spent = c.TokenUsage(input=3000, output=60)
        cli, _host, session = await self.make("auto", cli=OpencodeCli())
        with mock.patch.object(session_module.history, "last_seq", side_effect=[29, 27]) as last, \
                mock.patch.object(session_module.history, "spent", return_value=spent) as counted:
            cli.push({"id": cli.prompt_id, "error": {
                "code": -32603, "message": "Internal error: Response remained empty after two continuations",
                "data": {"service": "session", "errorName": "empty-response"}}})
            await self.turn_done(session)
        self.assertEqual(last.call_args.kwargs, {"before": 29})
        self.assertEqual(counted.call_args.args[1], 27)
        (end,) = self.seen(session, c.Error, c.TurnFinished)
        self.assertEqual((end.status, end.error, end.usage), ("completed", None, spent))

    async def test_an_overload_or_5xx_ends_the_turn_retryable_and_a_429_does_not(self):
        # OpenCode's failed prompt: JSON-RPC internal error, its data from OpenCode's ACPServiceFailureError
        for status, code in ((529, "overloaded"), (503, "api_error"), (500, "api_error"), (429, None), (None, None)):
            with self.subTest(status=status), mock.patch.object(session_module.local_models, "fix_for",
                                                                mock.AsyncMock(return_value=None)):
                cli, _host, session = await self.make("auto", cli=OpencodeCli())
                data = {"service": "session", "errorName": "provider.error", **({"status": status} if status else {})}
                cli.push({"id": cli.prompt_id, "error": {"code": -32603, "message": "Provider failed", "data": data}})
                await self.turn_done(session)
                seen = self.seen(session, c.Error, c.TurnFinished)
                errors = [(e.code, e.retryable, e.fatal) for e in seen if isinstance(e, c.Error)]
                self.assertEqual(errors, [(code, True, False)] if code else [])
                self.assertIsInstance(seen[-1], c.TurnFinished)
                self.assertEqual(seen[-1].status, "failed")
                self.assertEqual(seen[-1].error, f"API error {status}: Provider failed" if code else "Provider failed")

    async def test_ephemeral_close_deletes_children_first_once(self):
        cli, _host, session = await self.idle_session(persist=False)
        await self.child(cli)
        await self.child(cli, "ses_two")
        await asyncio.gather(session.close(1), session.close(1))
        self.assertEqual([m["params"]["sessionId"] for m in cli.wire if m["method"] == "session/delete"],
                         ["ses_child", "ses_two", "native-1"])
