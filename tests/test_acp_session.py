"""The shared ACP session with each CLI's additions, against the wire shapes
grok sent on 11-27 (a sealed probe session on its own login): permission
requests filled from their tool call, titles made from a machine name, Stop
answering what is open, questions, steering and usage."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from services.cowork_agent.acp.session import AcpSession, usage_of
from services.cowork_agent.acp.transport import AcpConnection
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.wording import unread
from services.cowork_agent.storm.engine import load_runtime

SID = "native-1"


class FakeCli:
    """An ACP agent on the other end of the pipe: answers the handshake, and lets a test
    send what the CLI would and read what XO answered."""

    def __init__(self, *, models=None, interject=None):
        self.interject = {"result": {"status": "queued"}} if interject is None else interject    # grok 1.0.116
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.exited = asyncio.Event()
        self.prompt_id = None
        self.answers: dict[int, asyncio.Future] = {}
        self.calls: list[dict] = []
        self.models = models
        self._next = 1000

    # ProcessHandle
    async def lines(self):
        while True:
            line = await self.inbox.get()
            if line is None:
                return
            yield line

    async def stderr(self):
        return
        yield

    async def wait(self):
        await self.exited.wait()
        return 0

    async def terminate(self, grace_s):
        self.exited.set()
        self.inbox.put_nowait(None)

    async def write(self, data: bytes):
        msg = json.loads(data)
        self.sent.append(msg)
        method = msg.get("method")
        if method == "initialize":
            self.reply(msg["id"], {"protocolVersion": 1, "authMethods": [{"id": "login"}],
                                   "agentCapabilities": {"loadSession": True}})
        elif method == "session/new":
            self.reply(msg["id"], {"sessionId": SID, **({"models": self.models} if self.models else {})})
        elif method == "session/load":
            self.reply(msg["id"], {})
        elif method == "session/prompt":
            self.prompt_id = msg["id"]
        elif method == "_x.ai/interject":
            self.calls.append(msg)
            self.reply(msg["id"], self.interject)
        elif method is None and msg.get("id") in self.answers:
            self.answers.pop(msg["id"]).set_result(msg)

    # what the CLI sends
    def push(self, msg: dict) -> None:
        self.inbox.put_nowait(json.dumps({"jsonrpc": "2.0", **msg}))

    def reply(self, key, result) -> None:
        self.push({"id": key, "result": result})

    def update(self, update: dict) -> None:
        self.push({"method": "session/update", "params": {"sessionId": SID, "update": update}})

    def request(self, method: str, params: dict) -> asyncio.Future:
        self._next += 1
        answer = asyncio.get_running_loop().create_future()
        self.answers[self._next] = answer
        self.push({"id": self._next, "method": method, "params": params})
        return answer

    def finish(self, result=None) -> None:
        self.reply(self.prompt_id, {"stopReason": "end_turn", **(result or {})})


class FakeHost:
    def __init__(self, *, decision=None, answer=None):
        self.decision = decision
        self.answer = answer
        self.requests: list[c.PermissionRequest] = []
        self.questions: list[c.Question] = []

    async def decide_permission(self, req):
        self.requests.append(req)
        if self.decision is None:
            await asyncio.Event().wait()                  # the person hasn't answered
        return self.decision

    async def answer_question(self, q):
        self.questions.append(q)
        return self.answer


class Signed:
    """A dialect whose login (``login_fingerprint``) a test changes; ``broken``: it can't be read."""

    tool_kinds: dict = {}
    internal_tools = frozenset()
    steer = None

    def __init__(self):
        self.login, self.broken = "a", False

    def requests(self):
        return {}

    def tool_name(self, call):
        return call.get("name")

    def invoked(self, name, args):
        return name, args

    def login_fingerprint(self):
        if self.broken:
            raise OSError("unreadable")
        return self.login


class LoginCheckTests(unittest.IsolatedAsyncioTestCase):
    """What an ACP process signed in with is checked at each turn boundary, as
    claude's is; a change found as a message comes holds it for a fresh one."""

    async def open(self):
        cli, dialect = FakeCli(), Signed()
        spec = c.SessionSpec(cwd="/work", permissions=c.PermissionPolicy(mode="bypass"))
        session = AcpSession("cse_1", spec, FakeHost(), None, cli, dialect=dialect, fingerprint="a")
        self.addAsyncCleanup(session.close, 1)
        await session.start("1.0", {}, identity="login")
        return cli, dialect, session

    async def events(self, session, until):
        seen = []
        async with asyncio.timeout(5):
            async for event in session.events():
                seen.append(event)
                if isinstance(event, until):
                    return seen

    async def test_a_change_between_turns_holds_the_message_for_a_fresh_process(self):
        cli, dialect, session = await self.open()
        dialect.login = "b"
        with self.assertRaises(c.RuntimeFailure) as caught:
            await session.send(c.UserInput(text="go"))
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("credentials_changed", True))
        notice = (await self.events(session, c.Notice))[-1]
        self.assertEqual(notice.code, "credentials_changed")
        self.assertEqual([m for m in cli.sent if m.get("method") == "session/prompt"], [])
        self.assertEqual(session.state, "idle")

    async def test_a_change_during_a_turn_is_reported_before_its_idle(self):
        cli, dialect, session = await self.open()
        await session.send(c.UserInput(text="go"))
        await asyncio.sleep(0)
        dialect.login = "b"
        cli.finish()
        seen = [type(e) for e in await self.events(session, c.SessionIdle)]
        self.assertLess(seen.index(c.TurnFinished), seen.index(c.Notice))
        self.assertLess(seen.index(c.Notice), seen.index(c.SessionIdle))       # the engine marks the recycle first

    async def test_no_change_or_an_unreadable_one_sends_as_before(self):
        cli, dialect, session = await self.open()
        dialect.broken = True
        await session.send(c.UserInput(text="go"))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(len([m for m in cli.sent if m.get("method") == "session/prompt"]), 1)
        cli.finish()
        seen = await self.events(session, c.SessionIdle)
        self.assertEqual([e for e in seen if isinstance(e, c.Notice)], [])


class AcpSessionTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, agent=None, *, host=None, models=None, interject=None, mode="ask", resume=None):
        cli = FakeCli(models=models, interject=interject)
        dialect = load_runtime(agent) if agent else None
        spec = c.SessionSpec(cwd="/work", permissions=c.PermissionPolicy(mode=mode), resume=resume)
        session = AcpSession("cse_1", spec, host or FakeHost(), None, cli, dialect=dialect)
        self.addAsyncCleanup(session.close, 1)
        await session.start("1.0", dialect.session_meta(spec) if dialect else {}, identity="login")
        return cli, session

    async def events(self, session, until):
        seen = []
        async with asyncio.timeout(5):
            async for event in session.events():
                seen.append(event)
                if isinstance(event, until):
                    return seen
        return seen

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0)

    async def test_stop_reasons_end_the_turn_as_claudes_results_do(self):
        # claude: its max-turns result fails the turn; a refusal or an output limit in a successful result completes it
        for reason, status in (("end_turn", "completed"), ("max_tokens", "completed"), ("refusal", "completed"),
                               ("max_turn_requests", "failed"), ("cancelled", "interrupted")):
            with self.subTest(reason=reason):
                cli, session = await self.open()
                await session.send(c.UserInput(text="go"))
                await self.settle()
                cli.reply(cli.prompt_id, {"stopReason": reason})
                done = [e for e in await self.events(session, c.SessionIdle) if isinstance(e, c.TurnFinished)]
                self.assertEqual([e.status for e in done], [status])
                self.assertEqual(done[0].error is not None, status == "failed")

    async def test_a_failed_prompt_fails_the_turn_with_no_retryable_error(self):
        cli, session = await self.open()
        await session.send(c.UserInput(text="go"))
        await self.settle()
        cli.push({"id": cli.prompt_id, "error": {"code": -32603, "message": "boom", "data": {"status": 503}}})
        seen = await self.events(session, c.SessionIdle)
        self.assertEqual([e for e in seen if isinstance(e, c.Error)], [])     # only a runtime marks an API failure
        self.assertEqual([(e.status, e.error) for e in seen if isinstance(e, c.TurnFinished)], [("failed", "boom")])

    async def test_a_cli_that_dies_mid_turn_is_a_crash_and_a_close_is_not(self):
        # as claude's session: Error(process_died) first, so the engine gives the message back to try again
        cli, session = await self.open()
        await session.send(c.UserInput(text="go"))
        await self.settle()
        await cli.terminate(0)                         # the CLI exits on its own
        seen = await self.events(session, c.SessionClosed)
        ends = [e for e in seen if isinstance(e, (c.Error, c.TurnFinished))]
        self.assertEqual([type(e).__name__ for e in ends], ["Error", "TurnFinished"])
        self.assertEqual((ends[0].code, ends[0].fatal, ends[0].retryable), ("process_died", True, True))
        self.assertEqual(ends[1].status, "failed")

        cli, session = await self.open()
        await session.send(c.UserInput(text="go"))
        await self.settle()
        await session.close(1)                         # XO closes it
        seen = await self.events(session, c.SessionClosed)
        self.assertEqual([e for e in seen if isinstance(e, c.Error)], [])
        # cut, not failed: the engine gives its message back when the session goes on
        self.assertEqual([(e.status, e.error) for e in seen if isinstance(e, c.TurnFinished)], [("interrupted", None)])

    def blocks(self, seen):
        """The turn's blocks as they were recorded, tool calls between them: (event, block id's tail, content)."""
        out = []
        for e in seen:
            if isinstance(e, c.TextDone):
                out.append(("text", e.block_id.split(":", 1)[1], e.text))
            elif isinstance(e, c.ThinkingDone):
                out.append(("thinking", e.block_id.split(":", 1)[1], e.steps))
            elif isinstance(e, (c.ToolStarted, c.TurnFinished)):
                out.append(type(e).__name__)
        return out

    def chunk(self, cli, text, message=None, kind="agent_message_chunk"):
        cli.update({"sessionUpdate": kind, "content": {"type": "text", "text": text},
                    **({"messageId": message} if message else {})})

    async def test_each_message_and_thought_is_a_block_of_its_own_in_the_order_they_came(self):
        # as OpenCode 2.6.7 sends them: a message id on each chunk, the thought's its own
        cli, session = await self.open()
        turn = await session.send(c.UserInput(text="go"))
        await self.settle()
        self.chunk(cli, "Looking at it. More.", "msg_1:reasoning:0", "agent_thought_chunk")
        self.chunk(cli, "First I'll ", "msg_1")
        self.chunk(cli, "check.", "msg_1")
        cli.update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "ls", "kind": "execute"})
        self.chunk(cli, "\n\n", "msg_2")                 # a message with no words before its tool call
        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
        self.chunk(cli, "All ", "msg_3")
        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "title": "late"})
        self.chunk(cli, "done.", "msg_3")               # a late update of an old call never cuts a sentence
        self.chunk(cli, "One more thing.", "msg_4")
        cli.finish()
        seen = await self.events(session, c.TurnFinished)
        self.assertEqual(self.blocks(seen), [
            ("thinking", "1:t", ("Looking at it.",)), ("text", "2", "First I'll check."), "ToolStarted",
            ("text", "4", "All done."), ("text", "5", "One more thing."), "TurnFinished"])
        self.assertEqual(seen[-1].text, "One more thing.")
        self.assertIsInstance([e for e in seen if isinstance(e, c.ThinkingDone)][0].duration_ms, int)
        self.assertNotIn(turn, [e.block_id for e in seen if isinstance(e, (c.TextDelta, c.TextDone))])

    async def test_the_words_before_a_file_are_done_once_the_model_starts_writing_it(self):
        cli, session = await self.open()
        await session.send(c.UserInput(text="go"))
        await self.settle()
        self.chunk(cli, "Writing it.")
        cli.update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "write", "name": "write", "status": "pending"})
        seen = await self.events(session, c.ToolInputDelta)
        self.assertEqual([type(e) for e in seen[-3:]], [c.TextDelta, c.TextDone, c.ToolInputDelta])
        await session.close()

    async def test_grok_s_messages_are_told_apart_by_its_own_notification(self):
        cli, session = await self.open("grok_build")

        def says(kind, sid=SID, **update):
            cli.push({"method": "_x.ai/session_notification",
                      "params": {"sessionId": sid, "update": {"sessionUpdate": kind, **update}}})
        await session.send(c.UserInput(text="go"))
        await self.settle()
        self.chunk(cli, "Half a sen")
        says("retry_state", type="retrying", attempt=1, error_type="api")     # it asks for the answer again
        self.chunk(cli, "The whole ")
        says("response_completed", sid="another-session")
        says("tool_call_delta_chunk")
        self.chunk(cli, "sentence.")
        says("response_completed")
        self.chunk(cli, "Your message, answered.")
        cli.finish()
        seen = await self.events(session, c.TurnFinished)
        self.assertEqual(self.blocks(seen), [("text", "1", "Half a sen"), ("text", "2", "The whole sentence."),
                                             ("text", "3", "Your message, answered."), "TurnFinished"])

    async def test_grok_s_retries_are_said_in_words_and_an_empty_ending_ends_the_turn(self):
        for stopped, status in ((False, "completed"), (True, "interrupted")):
            with self.subTest(stopped=stopped):
                cli, session = await self.open("grok_build")

                def retries(**update):
                    cli.push({"method": "_x.ai/session_notification", "params": {
                        "sessionId": SID, "update": {"sessionUpdate": "retry_state", "type": "retrying", **update}}})
                await session.send(c.UserInput(text="go"))
                await self.settle()
                retries(error_type="api", reason="API error (status 500 Internal Server Error): api_error: down")
                self.chunk(cli, "All done.")
                stop = asyncio.create_task(session.interrupt()) if stopped else retries(
                    error_type="empty_response", reason="empty response from model (no_visible_content)")
                await self.settle()
                cli.finish({"stopReason": "cancelled"})
                seen = await self.events(session, c.TurnFinished)
                if stop:
                    await stop
                self.assertEqual([e.message for e in seen if isinstance(e, c.Notice)],
                                 ["The model's service had an error, trying again"])
                self.assertEqual((seen[-1].status, seen[-1].text), (status, "All done."))
                self.assertEqual([m.get("method") for m in cli.sent].count("session/cancel"), 1)

    async def test_its_own_to_do_list_is_no_step_and_no_plan_card(self):
        cli, session = await self.open("grok_build")
        await session.send(c.UserInput(text="go"))
        cli.update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "todo_write", "rawInput": {"todos": []},
                    "_meta": {"x.ai/tool": {"name": "todo_write"}}})
        cli.update({"sessionUpdate": "plan", "entries": [{"content": "Look", "status": "pending"}]})
        await self.settle()
        cli.finish()
        seen = [e for e in await self.events(session, c.TurnFinished)
                if isinstance(e, (c.ToolStarted, c.PlanUpdated, c.Notice))]
        self.assertEqual([getattr(e, "kind", e) for e in seen], ["plan"])       # the kind no row is shown for

    async def test_a_message_the_silent_turn_never_read_is_asked_again(self):
        cli, session = await self.open("grok_build")
        turn = await session.send(c.UserInput(text="go"))
        await self.settle()
        self.assertIs(await session.send(c.UserInput(text="And the date?")), turn)
        cli.push({"method": "_x.ai/session_notification", "params": {"sessionId": SID, "update": {
            "sessionUpdate": "retry_state", "type": "retrying", "error_type": "empty_response"}}})
        await self.settle()
        cli.finish({"stopReason": "cancelled"})
        await self.settle()
        prompts = [m["params"]["prompt"] for m in cli.sent if m.get("method") == "session/prompt"]
        self.assertEqual([p[-1]["text"] for p in prompts], ["go", "And the date?"])
        self.chunk(cli, "It is Friday.")
        cli.finish()
        self.assertEqual((await self.events(session, c.TurnFinished))[-1].text, "It is Friday.")

    async def test_a_stop_while_the_silent_turn_ends_stops_it_and_keeps_the_unread_message(self):
        cli, session = await self.open("grok_build")
        await session.send(c.UserInput(text="go"))
        await self.settle()
        await session.send(c.UserInput(text="And the date?"))
        cli.push({"method": "_x.ai/session_notification", "params": {"sessionId": SID, "update": {
            "sessionUpdate": "retry_state", "type": "retrying", "error_type": "empty_response"}}})
        await self.settle()
        stop = asyncio.create_task(session.interrupt())
        await self.settle()
        cli.finish({"stopReason": "cancelled"})
        await stop
        self.assertEqual((await self.events(session, c.TurnFinished))[-1].status, "interrupted")
        await session.send(c.UserInput(text="next"))
        await self.settle()
        prompts = [[b["text"] for b in m["params"]["prompt"]] for m in cli.sent if m.get("method") == "session/prompt"]
        self.assertEqual([p[-2:] for p in prompts[1:]], [[unread("And the date?"), "next"]])

    async def test_a_message_counts_as_read_once_a_response_to_it_is_complete(self):
        for responses, kept in ((1, True), (2, False)):
            with self.subTest(responses=responses):
                cli, session = await self.open("grok_build")
                await session.send(c.UserInput(text="go"))
                await self.settle()
                self.chunk(cli, "First I look.")
                await self.settle()
                await session.send(c.UserInput(text="And the date?"))
                for _ in range(responses):
                    cli.push({"method": "_x.ai/session_notification", "params": {
                        "sessionId": SID, "update": {"sessionUpdate": "response_completed"}}})
                await self.settle()
                stop = asyncio.create_task(session.interrupt())
                await self.settle()
                cli.finish({"stopReason": "cancelled"})
                await stop
                await self.events(session, c.TurnFinished)
                await session.send(c.UserInput(text="next"))
                await self.settle()
                last = [m["params"]["prompt"] for m in cli.sent if m.get("method") == "session/prompt"][-1]
                self.assertEqual(unread("And the date?") in [b["text"] for b in last], kept)

    async def test_words_streamed_before_a_turn_was_cut_are_kept(self):
        async def dies(cli, session):
            await cli.terminate(0)

        async def closed(cli, session):
            await session.close(1)

        async def refused(cli, session):
            cli.push({"id": cli.prompt_id, "error": {"code": -32603, "message": "boom"}})
        for cut in (dies, closed, refused):
            with self.subTest(cut=cut.__name__):
                cli, session = await self.open()
                await session.send(c.UserInput(text="go"))
                await self.settle()
                self.chunk(cli, "That worked, now the")
                await self.settle()
                await cut(cli, session)
                seen = await self.events(session, c.TurnFinished)
                self.assertEqual(self.blocks(seen), [("text", "1", "That worked, now the"), "TurnFinished"])

    async def test_a_step_is_named_by_its_details_however_the_cli_sends_them(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        new, kept = Path(folder, "new.md"), Path(folder, "docs", "kept.md")
        kept.parent.mkdir()
        new.touch()
        kept.touch()
        for path in (new, new.parent, kept):        # both steps have written by the time they are read
            os.utime(path, (time.time() + 60,) * 2)
        calls = (("run_terminal_command", "shell", {"command": "ls"}, ("command", "ls", "ls")),
                 ("run_terminal_command", "shell", {"command": "ls", "description": "List files"},
                  ("command", "List files", "ls")),
                 ("read_file", "read", {"path": "src/a.py"}, ("read", "Read `a.py`", "/work/src/a.py")),
                 ("write_file", "write", {"path": str(new)}, ("create_file", "Write `new.md`", str(new))),
                 ("write_file", "write", {"path": str(kept)}, ("edit_file", "Write `kept.md`", str(kept))),
                 ("list_dir", "glob", {"path": "src", "pattern": "*.py"}, ("list", "List `*.py`", "*.py")),
                 ("spawn_subagent", "subagent", {"description": "Look around", "agent": "general"},
                  ("subagent", "Look around", "general")),
                 ("ask_user_question", "question", {"questions": [{"question": "Which?"}]}, ("ask", "Which?", None)))
        for agent, column in (("opencode", 1), ("grok_build", 0)):
            with self.subTest(agent):
                cli, session = await self.open(agent)
                await session.send(c.UserInput(text="go"))
                for n, call in enumerate(calls):
                    name, args = call[column], call[2]
                    if agent == "grok_build":
                        cli.update({"sessionUpdate": "tool_call", "toolCallId": str(n), "title": name, "rawInput": args,
                                    "_meta": {"x.ai/tool": {"name": name}}})
                        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": str(n), "content": [
                            {"type": "diff", "oldText": "old" if "kept" in call[3][1] else "", "newText": "new"}]})
                    else:                       # it names the tool before the model has written its input
                        cli.update({"sessionUpdate": "tool_call", "toolCallId": str(n), "title": name, "name": name,
                                    "status": "pending", "rawInput": {}})
                        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": str(n), "title": name,
                                    "status": "in_progress", "rawInput": args})
                await self.settle()
                cli.finish()
                started = [e for e in await self.events(session, c.TurnFinished) if isinstance(e, c.ToolStarted)]
                self.assertEqual([(e.kind, e.title, e.target) for e in started], [call[3] for call in calls])

    async def test_a_command_s_output_shows_once_and_its_exit_code_fails_it(self):
        for agent, raw in (("grok_build", {"type": "Bash", "exit_code": 3}), ("opencode", {"metadata": {"exit": 3}})):
            with self.subTest(agent):
                cli, session = await self.open(agent)
                await session.send(c.UserInput(text="go"))
                cli.update({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "x", "kind": "execute",
                            "rawInput": {"command": "make"}})
                for status, text in (("in_progress", "one\n"), ("in_progress", "one\ntwo\n"),
                                     ("completed", "one\ntwo\n")):
                    cli.update({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": status,
                                "content": [{"type": "content", "content": {"type": "text", "text": text}}],
                                **({"rawOutput": raw} if status == "completed" else {})})
                await self.settle()
                cli.finish()
                seen = await self.events(session, c.TurnFinished)
                self.assertEqual([e.delta for e in seen if isinstance(e, c.ToolOutputDelta)], ["one\n", "two\n"])
                self.assertEqual([(e.status, e.summary) for e in seen if isinstance(e, c.ToolFinished)],
                                 [("error", "exit 3: one")])

    async def test_a_cli_s_own_tool_names_are_reviewed_by_kind_through_its_hook(self):
        host = FakeHost(decision=c.PermissionDecision(allow=True))
        _cli, session = await self.open("grok_build", host=host)
        await session.send(c.UserInput(text="go"))
        self.assertTrue(await session.tool_hook({"tool_name": "search_replace", "tool_use_id": "t1",
                                                 "tool_input": {"file_path": "/work/a.py", "old_string": "a",
                                                                "new_string": "b"}}))
        self.assertTrue(await session.tool_hook({"tool_name": "ask_user_question", "tool_input": {"questions": []}}))
        self.assertEqual([(r.kind, r.summary, r.paths) for r in host.requests],
                         [("edit_file", "edit `/work/a.py`", ("/work/a.py",))])

    async def test_acp_hook_defers_in_auto_and_bypass(self):
        for mode in ("auto", "bypass"):
            with self.subTest(mode):
                host = FakeHost(decision=c.PermissionDecision(allow=False))
                _cli, session = await self.open("grok_build", host=host, mode=mode)
                await session.send(c.UserInput(text="go"))
                self.assertTrue(await session.tool_hook({"tool_name": "search_replace", "tool_use_id": "t1",
                                                         "tool_input": {"file_path": "/work/a.py"}}))
                self.assertEqual(host.requests, [])

    async def test_grok_meta_sent_on_resume(self):
        cli, session = await self.open("grok_build", mode="bypass", resume=SID)
        params = [msg["params"] for msg in cli.sent if msg.get("method") == "session/load"]
        self.assertEqual(params, [{"cwd": "/work", "mcpServers": [], "sessionId": SID,
                                   "_meta": {"autoMode": False, "yoloMode": True}}])
        self.assertEqual(session.native_id, SID)

    async def test_grok_s_question_is_put_to_the_person_and_answered_with_its_own_labels(self):
        host = FakeHost(answer={"0": "Blue"})
        cli, session = await self.open("grok_build", host=host)
        await session.send(c.UserInput(text="go"))
        reply = await asyncio.wait_for(cli.request("_x.ai/ask_user_question", {
            "sessionId": SID, "toolCallId": "q1", "mode": "default",
            "questions": [{"question": "Which colour?", "multiSelect": False,
                           "options": [{"label": "Red", "description": "warm"},
                                       {"label": "Blue (Recommended)", "description": "cool"}]}]}), 5)
        self.assertEqual(reply["result"], {"outcome": "accepted", "answers": {"Which colour?": "Blue (Recommended)"}})
        offered = host.questions[0].questions[0]["options"]
        self.assertEqual([(o["label"], o.get("recommended", False)) for o in offered],
                         [("Red", False), ("Blue", True)])

    async def test_an_unanswered_question_is_cancelled(self):
        cli, session = await self.open("grok_build", host=FakeHost(answer={}))
        await session.send(c.UserInput(text="go"))
        reply = await asyncio.wait_for(cli.request("_x.ai/ask_user_question", {
            "sessionId": SID, "questions": [{"question": "Which?", "options": [{"label": "A"}]}]}), 5)
        self.assertEqual(reply["result"], {"outcome": "cancelled"})

    async def test_a_message_sent_mid_turn_joins_it_where_the_cli_takes_one(self):
        cli, session = await self.open("grok_build")
        turn = await session.send(c.UserInput(text="go"))
        self.assertEqual(await session.send(c.UserInput(text="also this", context="[wake]")), turn)
        self.assertEqual(cli.calls[0]["params"], {"sessionId": SID, "text": "[wake]\n\nalso this"})
        self.assertEqual(load_runtime("grok_build").features().features["send_while_running"].behaviour, "steered")

    async def test_a_message_the_cli_doesnt_take_mid_turn_fails_as_retryable_and_leaves_the_turn_running(self):
        """Round 6: a refused steer raised a non-retryable failure the engine held for the person's next
        message; it is retryable, and the engine keeps the message for the turn's end."""
        cli, session = await self.open("grok_build", interject={"result": {"status": "rejected"}})
        await session.send(c.UserInput(text="go"))
        with self.assertRaises(c.RuntimeFailure) as failed:
            await session.send(c.UserInput(text="also this"))
        self.assertTrue(failed.exception.retryable)
        self.assertEqual(session.state, "running")
        self.assertEqual(len(cli.calls), 1)

    async def test_a_message_sent_once_the_cli_ended_the_turn_is_refused_not_joined_to_it(self):
        """Between a turn's end and its idle the session checks the login. A message joined to the turn
        there was credited to a turn that had ended: nothing read it, and the engine counted it handled."""
        cli, session = await self.open("grok_build")
        await session.send(c.UserInput(text="go"))
        await self.settle()
        checked, check = asyncio.Event(), session._check_login
        self.addCleanup(checked.set)

        async def slow_at_the_end():
            if asyncio.current_task() is session._task:
                await checked.wait()
            return await check()
        session._check_login = slow_at_the_end
        cli.finish()
        await self.events(session, c.TurnFinished)
        with self.assertRaises(c.RuntimeFailure) as failed:
            await session.send(c.UserInput(text="and this"))
        self.assertTrue(failed.exception.retryable)      # the engine keeps it for the turn's end
        self.assertEqual(cli.calls, [])
        checked.set()
        await self.events(session, c.SessionIdle)
        self.assertTrue(await session.send(c.UserInput(text="and this")))

    async def test_the_cli_s_current_model_is_reported_when_xo_chose_none(self):
        _cli, session = await self.open(models={"currentModelId": "grok-4.7", "availableModels": []})
        started = await self.events(session, c.SessionStarted)
        self.assertEqual(started[-1].model, "grok-4.7")

    async def test_grok_reports_its_context_from_the_last_model_call_against_its_models_window(self):
        models = {"currentModelId": "grok-4", "availableModels": [
            {"modelId": "grok-3", "_meta": {"totalContextTokens": 131072}},
            {"modelId": "grok-4", "_meta": {"totalContextTokens": 2000000}}]}
        cli, session = await self.open("grok_build", models=models)
        await session.send(c.UserInput(text="hi"))
        await self.settle()
        # _meta: the turn's last model call beside its sums (usage), as grok sent it
        cli.finish({"_meta": {"inputTokens": 90000, "outputTokens": 400, "totalTokens": 90400,
                              "usage": {"inputTokens": 170000, "outputTokens": 900, "cachedReadTokens": 80000}}})
        done = (await self.events(session, c.TurnFinished))[-1]
        self.assertEqual((done.usage.context_tokens, done.usage.context_window), (90400, 2000000))
        self.assertEqual((done.usage.input, done.usage.cache_read, done.usage.output), (90000, 80000, 900))

    async def test_grok_reports_no_context_without_its_models_window(self):
        cli, session = await self.open("grok_build")
        await session.send(c.UserInput(text="hi"))
        await self.settle()
        cli.finish({"_meta": {"totalTokens": 90400, "usage": {"inputTokens": 90000, "outputTokens": 400}}})
        done = (await self.events(session, c.TurnFinished))[-1]
        self.assertIsNone(done.usage.context_tokens)

    def test_usage_reads_both_spellings_of_cache_writes_and_reasoning(self):
        grok = usage_of({"inputTokens": 1000, "outputTokens": 50, "cachedReadTokens": 600,
                         "cacheCreationTokens": 100, "reasoningTokens": 30})
        agy = usage_of({"inputTokens": 1000, "outputTokens": 50, "cachedReadTokens": 600,
                        "cachedWriteTokens": 100, "thoughtTokens": 30})
        self.assertEqual(grok, agy)
        self.assertEqual((grok.input, grok.cache_read, grok.cache_write, grok.reasoning), (300, 600, 100, 30))
        self.assertIsNone(usage_of({"totalTokens": 5}))


class PolicyHost(FakeHost):
    """The host as a coordinator's: each request decided by core's own policy (``review.policy.decide``)."""

    def __init__(self):
        super().__init__()
        from pathlib import Path
        from services.cowork_agent.storm.review.paths import Places
        from services.cowork_agent.storm.review.policy import PolicyContext, SessionRef
        home = Path("/home/u")
        self.session = SessionRef(id="cse_c", role="coordinator", cwd=home / "project")
        self.ctx = PolicyContext(places=Places(
            session_folder=home / "project", home=home, state_root=home / ".quirq", worktree=None,
            project_folder=home / "project", worktrees_root=home / "project" / ".xo" / "worktrees",
            git_common_dir=home / "project" / ".git", cli_homes=(home / ".grok",), project_config_paths=()),
            now="2026-12-04T15:00:00Z")

    async def decide_permission(self, req):
        from services.cowork_agent.storm.review.policy import Action, decide
        self.requests.append(req)
        verdict = decide(Action.from_request(req, self.session), self.ctx)
        return c.PermissionDecision(allow=verdict.effect == "allow", message=verdict.message)


#: The options grok offers on ``session/request_permission`` (11-27).
OPTIONS = [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "reject", "kind": "reject_once"}]
COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:5002/mcp/space-comms")


class GrokMcpToolTests(unittest.IsolatedAsyncioTestCase):
    """grok reaches every MCP tool through its own ``search_tool`` and ``use_tool`` (grok 1.0.100,
    the lost+found coordinator on 12-04): XO reviews ``use_tool`` as the tool it calls, on both of
    grok's checks, and its catalog lookup as a read, so a coordinator's comms calls go through."""

    async def open(self, agent="grok_build", *, host=None, mode="deny_unasked", **_):
        cli = FakeCli()
        dialect = load_runtime(agent)
        spec = c.SessionSpec(cwd="/home/u/project", permissions=c.PermissionPolicy(mode=mode),
                             mcp_servers=(COMMS,))
        session = AcpSession("cse_c", spec, host or PolicyHost(), None, cli, dialect=dialect)
        self.addAsyncCleanup(session.close, 1)
        await session.start("1.0", dialect.session_meta(spec), identity="login")
        return cli, session

    events = AcpSessionTests.events

    def use_tool(self, cli, key, tool_input):
        """``use_tool`` as grok sends it: the call, then the update that names the tool it calls."""
        cli.update({"sessionUpdate": "tool_call", "toolCallId": key, "title": "use_tool", "rawInput": tool_input,
                    "_meta": {"x.ai/tool": {"name": "use_tool", "kind": "use_tool", "namespace": "grok_build"}}})
        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": key, "kind": "other",
                    "title": tool_input.get("tool_name", "use_tool"), "rawInput": {"variant": "UseTool", **tool_input}})

    async def test_use_tool_is_reviewed_as_the_mcp_tool_it_calls_and_a_coordinator_may_post(self):
        host = PolicyHost()
        cli, session = await self.open(host=host)
        await session.send(c.UserInput(text="go"))
        given = {"text": "Quiet so far.", "message_id": "cmsg_1"}
        self.use_tool(cli, "u1", {"tool_name": "xo_comms__post_message", "tool_input": given})
        # grok's PreToolUse hook names the tool use_tool calls; its permission request names use_tool.
        self.assertTrue(await session.tool_hook({"tool_name": "xo_comms__post_message", "tool_use_id": "u1",
                                                 "tool_input": given}))
        reply = await asyncio.wait_for(cli.request("session/request_permission", {
            "sessionId": SID, "options": OPTIONS,
            "toolCall": {"toolCallId": "u1", "title": "xo_comms__post_message", "kind": "other"}}), 5)
        self.assertEqual(reply["result"], {"outcome": {"outcome": "selected", "optionId": "allow"}})
        self.assertEqual([(r.tool, r.kind, r.mcp, dict(r.input), r.summary) for r in host.requests],
                         [("xo_comms__post_message", "mcp", ("xo_comms", "post_message"), given,
                           "call `post_message` on `xo_comms`")] * 2)
        cli.update({"sessionUpdate": "tool_call_update", "toolCallId": "u1", "status": "completed",
                    "rawOutput": {"type": "MCP", "output": {"OkayOutput": '{"message_id": "cmsg_2"}'}}})
        await AcpSessionTests.settle(self)
        cli.finish()
        seen = await self.events(session, c.TurnFinished)
        self.assertEqual([(e.tool, e.kind, e.title, e.target) for e in seen if isinstance(e, c.ToolStarted)],
                         [("xo_comms/post_message", "mcp", "`post_message` on `xo_comms`", "xo_comms/post_message")])
        self.assertEqual([e.summary for e in seen if isinstance(e, c.ToolFinished)], ['{"message_id": "cmsg_2"}'])

    async def test_its_catalog_lookup_runs_unreviewed_as_claude_s_does(self):
        host = PolicyHost()
        cli, session = await self.open(host=host)
        await session.send(c.UserInput(text="go"))
        lookup = {"query": "xo_comms post_message", "limit": 3}
        self.assertTrue(await session.tool_hook(
            {"tool_name": "search_tool", "tool_use_id": "s1", "tool_input": lookup}))
        cli.update({"sessionUpdate": "tool_call", "toolCallId": "s1", "title": "search_tool", "rawInput": lookup,
                    "_meta": {"x.ai/tool": {"name": "search_tool", "kind": "search_tool"}}})
        reply = await asyncio.wait_for(cli.request("session/request_permission", {
            "sessionId": SID, "options": OPTIONS, "toolCall": {"toolCallId": "s1"}}), 5)
        self.assertEqual(reply["result"], {"outcome": {"outcome": "selected", "optionId": "allow"}})
        self.assertTrue(await session.tool_hook({"tool_name": "todo_write", "tool_use_id": "t1", "tool_input": {}}))
        self.assertEqual(host.requests, [])
        # Only its bookkeeping: grok's other tools of kind "other" are still reviewed (a coordinator is denied them).
        self.assertFalse(await session.tool_hook({"tool_name": "monitor", "tool_use_id": "m1", "tool_input": {}}))
        self.assertEqual([r.tool for r in host.requests], ["monitor"])

    async def test_a_coordinator_still_may_not_reach_another_server_or_a_shell_through_use_tool(self):
        host = PolicyHost()
        cli, session = await self.open(host=host)
        await session.send(c.UserInput(text="go"))
        for key, tool_input in (("u1", {"tool_name": "github__create_issue", "tool_input": {"title": "x"}}),
                                ("u2", {"tool_name": "run_terminal_command", "tool_input": {"command": "rm -rf x"}}),
                                ("u3", {"tool_name": "post_message", "tool_input": {"text": "x"}}),
                                ("u4", {"file": "/tmp/mcp-call.json"}),
                                ("u5", {"tool_name": "xo_comms__post_message", "tool_input": "not an object"})):
            with self.subTest(key):
                self.use_tool(cli, key, tool_input)
                reply = await asyncio.wait_for(cli.request("session/request_permission", {
                    "sessionId": SID, "options": OPTIONS, "toolCall": {"toolCallId": key, "kind": "other"}}), 5)
                self.assertEqual(reply["result"], {"outcome": {"outcome": "selected", "optionId": "reject"}})
        self.assertEqual([(r.tool, r.kind) for r in host.requests],
                         [("github__create_issue", "other"), ("run_terminal_command", "command"),
                          ("post_message", "other"), ("use_tool", "other"), ("use_tool", "other")])

    def test_only_use_tool_is_unwrapped(self):
        grok = load_runtime("grok_build")
        self.assertEqual(grok.invoked("use_tool", {"tool_name": " a__b ", "tool_input": {"x": 1}}), ("a__b", {"x": 1}))
        self.assertEqual(grok.invoked("use_tool", {"tool_name": "a__b"}), ("a__b", {}))
        self.assertEqual(grok.invoked("Use_Tool", {"tool_name": "a__b"}), ("a__b", {}))
        self.assertEqual(grok.invoked("read_file", {"tool_name": "a__b"}), ("read_file", {"tool_name": "a__b"}))
        self.assertEqual(grok.invoked("use_tool", {"tool_name": ""}), ("use_tool", {"tool_name": ""}))



class BrokenCli(FakeCli):
    """A CLI that can't run: it says why on stderr and exits."""

    def __init__(self, *, seen_first):
        super().__init__()
        self.seen_first = seen_first
        if seen_first == "output":
            self.inbox.put_nowait(None)

    async def stderr(self):
        yield b"error: node not found\n"

    async def write(self, data):
        if self.seen_first == "input":
            self.inbox.put_nowait(None)
            raise BrokenPipeError("opencode: stdin is closed")


class BrokenCliTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cli_that_cannot_start_says_why_whichever_pipe_shows_it_first(self):
        for seen_first in ("input", "output"):
            with self.subTest(seen_first):
                rpc = AcpConnection(BrokenCli(seen_first=seen_first), on_update=None, on_request=None)
                self.addAsyncCleanup(rpc.close, 1)
                with self.assertRaises(c.RuntimeFailure) as failed:
                    await rpc.call("initialize", {})
                self.assertEqual(failed.exception.message, "The CLI exited before answering: error: node not found")
                self.assertFalse(failed.exception.retryable)


class CrashingCli(FakeCli):
    """A CLI that dies as soon as it is given a prompt."""

    async def write(self, data: bytes):
        await super().write(data)
        if self.sent[-1].get("method") == "session/prompt":
            await self.terminate(0)


class AcpCrashInStormTests(unittest.IsolatedAsyncioTestCase):
    """The engine end to end: an ACP CLI that dies mid-turn gets its message back, and the next process runs it."""

    async def asyncSetUp(self):
        from tests.storm_engine_kit import Kit
        self.kit = Kit()

    async def asyncTearDown(self):
        await self.kit.close()

    async def test_a_message_whose_cli_died_mid_turn_is_delivered_again(self):
        from services.cowork_agent.adapters.claude_code.runtime import ClaudeRuntime
        from tests.storm_engine_kit import message
        clis = [CrashingCli(), FakeCli()]
        opened = []

        class AcpOverFakes(ClaudeRuntime):      # the kit's runtime for describe(); its sessions are ACP ones
            async def open(self, spec, host, *, session_id):
                cli = clis[len(opened)]
                # the engine's comms server needs a real runtime's MCP setup: a fake CLI starts none
                session = AcpSession(session_id, dataclasses.replace(spec, mcp_servers=()), host, self.check(spec), cli)
                await session.start("1.0", {}, identity="login")
                opened.append(cli)
                return session

        kit = self.kit
        kit.scenario([])
        engine = await kit.boot_with(AcpOverFakes(claude_home=kit.home / ".claude"))
        sid = await kit.session()
        await engine.deliver(sid, message(1, "do not lose me"))
        crashed = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual((crashed.data["status"], crashed.data["error_class"]), ("failed", "process_died"))
        await kit.until(lambda: kit.rows("SELECT redelivery FROM wakes")[0][0] == 1)
        def tried_again():
            kit.clock.advance(1)                     # the backoff's timer, set once the crash is recorded
            return len(opened) == 2 and opened[1].prompt_id is not None
        await kit.until(tried_again)
        prompt = next(m for m in opened[1].sent if m.get("method") == "session/prompt")
        self.assertIn("do not lose me", json.dumps(prompt["params"]["prompt"]))
        opened[1].finish()
        done = await kit.recorder.seen("turn.finished", count=2, session_id=sid)
        self.assertEqual(done.data["status"], "finished")
        await kit.until(lambda: kit.rows("SELECT state FROM wakes")[0][0] != "queued")


if __name__ == "__main__":
    unittest.main()
