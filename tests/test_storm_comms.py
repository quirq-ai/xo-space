"""``xo_comms`` (storm design ch 12): the endpoint and its tokens, each role's
tools, the lines of talk, one transaction per call, and each tool's effect.

Proofs ch 18 §2 asks of PR 10: a stale epoch's token gets ``409
epoch_stale``; each role sees only its tools; the lines of talk are enforced.
"""

from __future__ import annotations

import json
import re
import unittest
from importlib import resources

from services.cowork_agent.storm.chats import ChatRefused, memory, rows, views
from services.cowork_agent.storm.comms import tools
from services.cowork_agent.storm.engine import Wake
from services.cowork_agent.storm.engine.specs import token_digest
from tests.fakes import claude
from tests.storm_comms_kit import CHOICE, CommsTestCase
from tests.storm_engine_kit import AGENT, SID

#: ch 12 §3, written out here on its own so the table in the code is checked
#: against the design, not against itself. Every role has the job tools.
JOBS = {"create_job", "list_jobs", "cancel_job"}
#: Every role has the agent tools too.
PERSONAS = {"create_persona", "list_personas"}
#: Threads and coordinators have the timer and lease tools (w5-w7-design W6).
TIMERS = {"wake_me", "cancel_wake", "lease", "release"}
DESIGN = {
    "workspace-coordinator": {"post_message", "react", "no_reply_needed", "forward_to_project", "no_such_project",
                              "propose_project", "list_projects", "fetch_project_card", "fetch_thread", "fetch_timeline",
                              "read_memory", "update_memory", "ask", "withdraw_ask", "list_review",
                              "annotate_review", "fetch_messages", "search_messages", "read_state", "handoff_note",
                              *JOBS, *PERSONAS, *TIMERS,
                              # 12-21: it runs a project's thread tools in the project it names, as its coordinator.
                              "set_goal", "create_task", "message_thread", "stop_thread", "continue_thread",
                              "change_thread_setup", "list_thread_sessions", "set_thread_resolved", "rename_thread",
                              "set_thread_label", "add_todo", "update_todo", "list_todos", "share_files",
                              "manage_runtime", "list_models"},
    "project-coordinator": {"post_message", "react", "no_reply_needed", "create_task", "message_thread",
                            "stop_thread", "continue_thread", "change_thread_setup", "list_thread_sessions",
                            "fetch_thread", "fetch_timeline",
                            "set_thread_resolved", "read_memory", "update_memory", "ask", "withdraw_ask",
                            "list_review", "annotate_review", "add_todo", "update_todo", "list_todos",
                            "fetch_messages", "search_messages", "rename_thread", "set_thread_label", "set_goal",
                            "read_state", *JOBS, *PERSONAS, *TIMERS, "handoff_note", "manage_runtime", "list_models"},
    "thread": {"reply", "update_status", "report", "submit_result", "react", "no_reply_needed", "ask", "fetch_thread",
               "fetch_timeline", "set_thread_resolved", "read_memory", "withdraw_ask", "add_todo",
               "update_todo", "list_todos", "share_files", "fetch_messages", "rename_thread", "set_thread_label",
               "read_state", *JOBS, *PERSONAS, *TIMERS, "list_models"},
    "plain": {"ask", "withdraw_ask", "add_todo", "update_todo", "list_todos", "share_files", "read_state", *JOBS,
              *PERSONAS, "list_models"},
}


class TokenTests(CommsTestCase):
    async def test_a_token_is_minted_at_attach_for_that_epoch_and_never_stored(self) -> None:
        await self.boot([*claude.initialize(), claude.user_message(), claude.init(SID),
                         claude.mcp_call("post_message", {"text": "hi from the agent"}),
                         *claude.text_turn(SID, "done"), claude.idle(SID)])
        chat = await self.project()
        coordinator = await self.coordinator(chat)
        await self.kit.engine.deliver(coordinator, _wake("msg:1", "hello"))
        await self.kit.until(lambda: self.kit.runs() and self.kit.runs()[0].get("mcp"))
        run = self.kit.runs()[0]
        token = run["env"]["XO_COMMS_TOKEN"]
        stored = self.rows("SELECT spec FROM sessions WHERE id = ?", (coordinator,))[0][0]
        self.assertNotIn(token, stored)
        epoch = self.rows("SELECT epoch FROM sessions WHERE id = ?", (coordinator,))[0][0]
        self.assertEqual(self.rows("SELECT session_id, epoch FROM comms_tokens WHERE sha256 = ?",
                                   (token_digest(token),)), [(coordinator, epoch)])
        self.assertEqual(run["mcp"][0]["status"], 200)
        posted = self.rows("SELECT author_kind, author_session_id, text FROM messages WHERE chat_id = ?",
                           (chat["id"],))
        self.assertEqual(posted, [("agent", coordinator, "hi from the agent")])

    async def test_an_attach_keeps_only_its_own_and_the_previous_epochs_tokens(self) -> None:
        await self.boot([*claude.initialize(), claude.user_message(), claude.init(SID),
                         *claude.text_turn(SID, "done"), claude.idle(SID)])
        coordinator = await self.coordinator(await self.project())
        epoch = self.rows("SELECT epoch FROM sessions WHERE id = ?", (coordinator,))[0][0]
        await self.kit.engine.write(lambda w: w.tx.conn.executemany(
            "INSERT INTO comms_tokens (sha256, session_id, epoch, created_at) VALUES (?, ?, ?, ?)",
            [(f"{n:064x}", coordinator, epoch - 1 + n, w.now) for n in range(2)]))      # the two before it
        await self.kit.engine.deliver(coordinator, _wake("msg:1", "hello"))
        await self.kit.until(lambda: self.kit.runs())
        self.assertEqual(self.rows("SELECT epoch FROM comms_tokens WHERE session_id = ? ORDER BY epoch",
                                   (coordinator,)), [(epoch,), (epoch + 1,)])

    async def test_unknown_stale_and_retired_tokens(self) -> None:
        await self.boot()
        coordinator = await self.coordinator(await self.project())
        token = await self.token(coordinator)
        self.assertEqual((await self.rpc(token, "tools/list")).status_code, 200)
        for bad in (None, "not-a-token"):
            with self.subTest(bad=bad):
                response = await self.rpc(bad, "tools/list")
                self.assertEqual(response.status_code, 401)
        await self.kit.engine.write(lambda w: w.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ?",
                                                        (coordinator,)))
        stale = await self.rpc(token, "tools/call", {"name": "post_message", "arguments": {"text": "late"}})
        self.assertEqual((stale.status_code, stale.json()["error"]["data"]["code"]), (409, "epoch_stale"))
        self.assertEqual(self.rows("SELECT count(*) FROM messages")[0][0], 0)
        fresh = await self.token(coordinator)
        await self.kit.engine.write(lambda w: w.execute("UPDATE sessions SET retired_at = ? WHERE id = ?",
                                                        (w.now, coordinator)))
        retired = await self.rpc(fresh, "tools/list")
        self.assertEqual((retired.status_code, retired.json()["error"]["data"]["code"]), (401, "session_retired"))

    async def test_a_call_racing_a_new_attach_is_fenced(self) -> None:
        await self.boot()
        coordinator = await self.coordinator(await self.project())
        token = await self.token(coordinator)
        engine = self.kit.engine
        original = engine.write

        async def bump_first(fn):          # a new process attaches between the lookup and the write
            await original(lambda w: w.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ?", (coordinator,)))
            engine.write = original
            return await original(fn)
        engine.write = bump_first
        response = await self.rpc(token, "tools/call", {"name": "post_message", "arguments": {"text": "x"}})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.rows("SELECT count(*) FROM messages")[0][0], 0)

    async def test_only_loopback_callers_and_never_a_browser_page(self) -> None:
        await self.boot()
        token = await self.token(await self.coordinator(await self.project()))
        response = await self.rpc(token, "tools/list", Origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(response.status_code, 403)

    async def test_json_rpc_basics(self) -> None:
        await self.boot()
        token = await self.token(await self.coordinator(await self.project()))
        init = (await self.rpc(token, "initialize", {"protocolVersion": "2025-06-18"})).json()["result"]
        self.assertEqual((init["protocolVersion"], init["serverInfo"]["name"]), ("2025-06-18", "xo_comms"))
        self.assertEqual((await self.rpc(token, "ping")).json()["result"], {})
        note = await self.http.post(tools.PATH, json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                                    headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(note.status_code, 202)
        self.assertEqual((await self.rpc(token, "nope")).json()["error"]["code"], -32601)
        self.assertEqual((await self.http.get(tools.PATH)).status_code, 405)


class RoleTableTests(unittest.TestCase):
    def test_the_tool_table_is_the_designs(self) -> None:
        self.assertEqual({role: set(names) for role, names in tools.ROLE_TOOLS.items()}, DESIGN)
        self.assertEqual(tools.terminal_tools("plain"), ())
        self.assertEqual(set(tools.terminal_tools("thread")), {"reply", "update_status", "report", "submit_result",
                                                               "react", "no_reply_needed"})

    def test_every_tool_a_role_prompt_names_is_one_of_that_roles(self) -> None:
        prompts = resources.files("services.cowork_agent.storm.presets").joinpath("prompts")
        for name, role in (("workspace_coordinator", "workspace-coordinator"),
                           ("project_coordinator", "project-coordinator"), ("thread", "thread")):
            text = prompts.joinpath(f"{name}.md").read_text(encoding="utf-8")
            named = {w for w in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text) if w in tools.TOOLS}
            with self.subTest(name):
                self.assertTrue(named)
                self.assertLessEqual(named, set(tools.ROLE_TOOLS[role]))


class RoleTests(CommsTestCase):
    async def test_each_role_sees_and_can_call_only_its_tools(self) -> None:
        await self.boot()
        chat = await self.project()
        tokens = {"project-coordinator": await self.token(await self.coordinator(chat)),
                  "workspace-coordinator": await self.token(await self.coordinator(await self.chats.workspace()))}
        for role, token in tokens.items():
            with self.subTest(role):
                self.assertEqual(set(await self.tool_names(token)), DESIGN[role])
                other = next(n for n in tools.TOOLS if n not in DESIGN[role])
                self.assertIn("is not a tool for", await self.refused(token, other))


class LinesOfTalkTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        self.root = await self.owner_message(self.chat, "Fix the login page")
        started = await self.call(self.pc_token, "create_task", message_id=self.root["id"],
                                  title="Fix login", instructions="The form posts to the wrong URL.",
                                  project_ack="On it.", ack="Starting.", **CHOICE)
        self.thread_session = started["session_id"]
        self.thread_token = await self.token(self.thread_session)

    async def test_starting_a_thread_records_the_brief_hop_and_one_wake_with_brief_and_message(self) -> None:
        thread = self.thread_rows(("title", "state", "session_id", "cwd"), ts=self.root["id"])[0]
        self.assertEqual(thread[:3], ("Fix login", "working", self.thread_session))
        self.assertEqual(thread[3], str(self.kit.projects / "demo"))         # not a git repo: the project folder
        note = self.rows("SELECT author_kind, text FROM messages WHERE thread_ts = ? AND author_kind = 'system'",
                         (self.root["id"],))
        self.assertEqual(len(note), 1)
        preset, role = self.rows("SELECT preset, role FROM sessions WHERE id = ?", (self.thread_session,))[0]
        self.assertEqual((preset, role), ("thread", "thread"))
        kind, src, dst, via, cause, state = self.rows("SELECT kind, from_session, to_session, via, cause, state "
                                                      "FROM hops")[0]
        self.assertEqual((kind, src, dst, json.loads(via), cause, state),
                         ("brief", self.pc, self.thread_session, ["project"], self.root["id"], "sent"))
        [(wake_id, priority, text)] = self.wakes(self.thread_session)
        self.assertTrue(wake_id.startswith("deleg:hop_"))
        self.assertEqual(priority, "next")
        self.assertIn('<relay from="project-coordinator"', text)
        self.assertIn('role="initiator"', text)
        self.assertIn("Fix the login page", text)
        self.assertEqual(await self.refused(self.pc_token, "create_task", message_id=self.root["id"],
                                            title="again", instructions="x", **CHOICE),
                         f"Message {self.root['id']} already has a thread; send it a follow-up with message_thread.")

    async def test_a_thread_talks_only_to_its_own_project_coordinator(self) -> None:
        asked = await self.call(self.thread_token, "ask", to="coordinator", question="Which URL is right?")
        hop = self.rows("SELECT kind, from_session, to_session, to_role FROM hops WHERE id = ?", (asked["hop_id"],))
        self.assertEqual(hop, [("ask", self.thread_session, self.pc, "project-coordinator")])
        self.assertIn(f"deleg:{asked['hop_id']}", [w[0] for w in self.wakes(self.pc)])
        # It has no tool that reaches the workspace or another thread …
        names = set(await self.tool_names(self.thread_token))
        self.assertFalse(names & {"message_thread", "forward_to_project", "create_task"})
        self.assertIn("one of founder, coordinator", await self.refused(self.thread_token, "ask", to="workspace",
                                                                        question="q"))
        # … and can't act on another thread or cite another chat's words.
        other = await self.owner_message(self.chat, "Another task")
        await self.call(self.pc_token, "create_task", message_id=other["id"], title="Other",
                        instructions="x", **CHOICE)
        self.assertIn("own thread", await self.refused(self.thread_token, "fetch_thread", thread_id=other["id"]))
        self.assertIn("no message", (await self.refused(self.thread_token, "react", message_id=other["id"],
                                                          emoji="👍")).lower())
        # A real message of this chat outside the thread's lane: a plain refusal, no integrity card.
        self.assertIn("ask your coordinator", (await self.refused(
            self.thread_token, "ask", to="coordinator", question="see", context_message_ids=[other["id"]])).lower())
        self.assertEqual(self.rows("SELECT count(*) FROM review_items WHERE kind = 'integrity'"), [(0,)])
        # An id that isn't there: the founder's card, naming the tool, the id and why.
        self.assertIn("can reach", await self.refused(self.thread_token, "ask", to="coordinator", question="see",
                                                        context_message_ids=["cmsg_made_up"]))
        [(title, detail)] = self.rows("SELECT title, detail FROM review_items WHERE kind = 'integrity'")
        detail = json.loads(detail)
        self.assertEqual((title, detail["reason"], detail["tool"], detail["message_id"]),
                         ("Agent authority check failed", "invalid_founder_citation", "ask", "cmsg_made_up"))
        self.assertIn("'cmsg_made_up' in ask", detail["text"])
        self.assertNotIn("envelope", detail["text"])

    async def test_the_coordinator_answers_its_threads_question_and_reopens_a_resolved_thread(self) -> None:
        asked = await self.call(self.thread_token, "ask", to="coordinator", question="Which URL?")
        await self.call(self.thread_token, "set_thread_resolved", resolved=True)
        answered = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="Use /api/login.")
        self.assertTrue(answered["reopened"])
        self.assertEqual(self.rows("SELECT kind, cause FROM hops WHERE id = ?", (answered["hop_id"],)),
                         [("answer", asked["hop_id"])])
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (asked["hop_id"],)), [("answered",)])
        self.assertEqual(self.thread_rows(("state", "resolved_at"), ts=self.root["id"]),
                         [("working", None)])

    async def test_a_coordinator_cites_any_message_of_its_own_chat_with_its_true_author(self) -> None:
        agent_said = await self.call(self.pc_token, "post_message", text="Shall I move the form to /login?")
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"],
                               context_message_ids=[agent_said["message_id"]])
        self.assertTrue(sent["delivered"])
        text = self.wakes(self.thread_session)[-1][2]
        self.assertIn(f'id="{agent_said["message_id"]}" author="agent" role="project-coordinator"', text)
        self.assertIn("Shall I move the form to /login?", text)
        self.assertNotIn('author="user"', text.split("Shall I move")[0].rsplit("<cited", 1)[-1])
        self.assertEqual(self.rows("SELECT count(*) FROM review_items WHERE kind = 'integrity'"), [(0,)],
                         "citing a real message in scope is no authority claim")
        elsewhere = await self.owner_message(await self.project("other"), "not yours")
        self.assertIn("can reach", await self.refused(
            self.pc_token, "message_thread", thread_id=self.root["id"], context_message_ids=[elsewhere["id"]]))
        self.assertEqual(self.rows("SELECT count(*) FROM review_items WHERE kind = 'integrity'"), [(1,)])

    async def test_the_owners_bare_yes_carries_the_proposal_it_answers(self) -> None:
        proposal = await self.call(self.pc_token, "post_message", text="Shall I also add rate limiting?")
        yes = await self.owner_message(self.chat, "yes")
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"],
                               context_message_ids=[yes["id"]])
        hop_ids = json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?", (sent["hop_id"],))[0][0])
        self.assertEqual(hop_ids, [proposal["message_id"], yes["id"]], "the proposal first, then the owner's answer")
        text = self.wakes(self.thread_session)[-1][2]
        self.assertLess(text.index("Shall I also add rate limiting?"), text.index(f'id="{yes["id"]}" author="user"'))
        # A reply names what it answers, wherever that is.
        later = await self.call(self.pc_token, "post_message", text="Unrelated note.")
        reply = await self.kit.engine.write(lambda w: __import__(
            "services.cowork_agent.storm.chats.rows", fromlist=["rows"]).add_message(
            w, chat_id=self.chat["id"], author_kind="owner", author_id="owner", text="no",
            reply_to=proposal["message_id"]))
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"],
                               context_message_ids=[reply["id"]])
        self.assertEqual(json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?", (sent["hop_id"],))[0][0]),
                         [proposal["message_id"], reply["id"]])
        self.assertNotIn(later["message_id"], self.wakes(self.thread_session)[-1][2])

    async def test_what_acts_in_the_owners_name_still_needs_their_own_message(self) -> None:
        agent_said = await self.call(self.pc_token, "post_message", text="I think we should stop it.")
        self.assertIn("owner's word", await self.refused(
            self.pc_token, "set_goal", message_id=agent_said["message_id"], title="Ship it",
            ends_at="2099-01-01T00:00:00Z"))
        self.assertEqual(self.rows("SELECT count(*) FROM review_items WHERE kind = 'integrity'"), [(0,)])

    async def test_project_and_workspace_coordinators_ask_and_answer_each_other(self) -> None:
        asked = await self.call(self.pc_token, "ask", to="workspace", question="Who owns the auth service?",
                                on_behalf_of=self.root["id"])
        workspace = await self.chats.workspace()
        ws = self.rows("SELECT id FROM sessions WHERE chat_id = ? AND role = 'workspace-coordinator'",
                       (workspace["id"],))[0][0]
        kind, to, via, thread_ts = self.rows("SELECT kind, to_session, via, thread_ts FROM hops WHERE id = ?",
                                             (asked["hop_id"],))[0]
        self.assertEqual((kind, to, json.loads(via), thread_ts), ("ask", ws, ["thread", "project"], self.root["id"]))
        [(_wake_id, _priority, text)] = self.wakes(ws)
        self.assertIn("forward_to_project", text)
        ws_token = await self.token(ws)
        answered = await self.call(ws_token, "forward_to_project", project="demo", note="The platform team.")
        self.assertEqual(self.rows("SELECT kind, cause, from_session, to_session FROM hops WHERE id = ?",
                                   (answered["hop_id"],)), [("answer", asked["hop_id"], ws, self.pc)])
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (asked["hop_id"],)), [("answered",)])
        # 12-21: the workspace also runs a project's thread tools itself, naming the project.
        listed = {t["name"]: t for t in (await self.rpc(ws_token, "tools/list")).json()["result"]["tools"]}
        for name in ("message_thread", "create_task"):
            self.assertIn("project", listed[name]["inputSchema"]["required"])

    async def test_forwarding_copies_the_owners_words_and_carries_the_path(self) -> None:
        workspace = await self.chats.workspace()
        ws = await self.coordinator(workspace)
        ws_token = await self.token(ws)
        said = await self.owner_message(workspace, "In demo, add dark mode")
        forwarded = await self.call(ws_token, "forward_to_project", project="demo", context_message_ids=[said["id"]])
        [copy] = forwarded["forwarded_message_ids"]
        row = self.rows("SELECT chat_id, author_kind, text, extra FROM messages WHERE id = ?", (copy,))[0]
        self.assertEqual(row[:3], (self.chat["id"], "owner", "In demo, add dark mode"))
        self.assertEqual(json.loads(row[3])["forwarded_from"], {"chat_id": workspace["id"], "message_id": said["id"],
                                                                "via": ["workspace"],
                                                                "root": {"chat_id": workspace["id"],
                                                                         "message_id": said["id"]}})
        started = await self.call(self.pc_token, "create_task", message_id=copy, title="Dark mode",
                                  instructions="x", **CHOICE)
        self.assertEqual(json.loads(self.rows("SELECT via FROM hops WHERE id = ?", (started["hop_id"],))[0][0]),
                         ["workspace", "project"])
        self.assertIn("no project", (await self.refused(ws_token, "forward_to_project", project="nope",
                                                         note="x")).lower())

    async def _pass_on(self, from_chat: dict, from_token: str, cited: list[str], to: str) -> dict:
        """Ask the workspace citing ``cited``, then have it forward the ask to project ``to``; returns the forward."""
        asked = await self.call(from_token, "ask", to="workspace", question=f"Please have {to} do this.",
                                context_message_ids=cited)
        carried = json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?", (asked["hop_id"],))[0][0])
        ws_token = await self.token(await self.coordinator(await self.chats.workspace()))
        return await self.call(ws_token, "forward_to_project", project=to, ask_id=asked["hop_id"],
                               context_message_ids=carried)

    def forwarded(self, message_id: str) -> dict:
        return json.loads(self.rows("SELECT extra FROM messages WHERE id = ?", (message_id,))[0][0])["forwarded_from"]

    async def test_a_message_passed_back_to_its_own_chat_is_cited_there_not_copied(self) -> None:
        """A copy passed back to its own chat is cited there, never copied again as if the owner wrote twice."""
        said = await self.owner_message(self.chat, "Ask xc to build the composer")
        xc = await self.project("xc")
        sent = await self._pass_on(self.chat, self.pc_token, [said["id"]], "xc")
        copy = sent["forwarded_message_ids"][-1]
        self.assertEqual(self.forwarded(copy)["root"], {"chat_id": self.chat["id"], "message_id": said["id"]})
        xc_token = await self.token(await self.coordinator(xc))
        before = self.rows("SELECT count(*) FROM messages WHERE chat_id = ? AND author_kind = 'owner'",
                           (self.chat["id"],))
        back = await self._pass_on(xc, xc_token, [copy], "demo")
        self.assertEqual(back["forwarded_message_ids"], [])
        self.assertIn(said["id"], back["cited_in_place"])
        self.assertEqual(self.rows("SELECT count(*) FROM messages WHERE chat_id = ? AND author_kind = 'owner'",
                                   (self.chat["id"],)), before, "no copy of the owner's message back in its chat")
        self.assertIn(said["id"], json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?",
                                                       (back["hop_id"],))[0][0]))
        text = self.wakes(self.pc)[-1][2]
        self.assertIn(f'<cited id="{said["id"]}" author="user"', text)
        self.assertNotIn('reason="mention"', text, "the owner's own message wakes no one as a new message")

    async def test_a_copy_of_a_copy_keeps_the_first_messages_root(self) -> None:
        said = await self.owner_message(self.chat, "Ask xc to build the composer")
        xc, zz = await self.project("xc"), await self.project("zz")
        copy = (await self._pass_on(self.chat, self.pc_token, [said["id"]], "xc"))["forwarded_message_ids"][-1]
        root = {"chat_id": self.chat["id"], "message_id": said["id"]}
        # A copy made before copies carried their root is followed back to it.
        await self.kit.engine.write(lambda w: w.execute(
            "UPDATE messages SET extra = json_remove(extra, '$.forwarded_from.root') WHERE id = ?", (copy,)))
        xc_token = await self.token(await self.coordinator(xc))
        again = (await self._pass_on(xc, xc_token, [copy], "zz"))["forwarded_message_ids"][-1]
        self.assertEqual(self.rows("SELECT chat_id FROM messages WHERE id = ?", (again,)), [(zz["id"],)])
        forwarded = self.forwarded(again)
        self.assertEqual((forwarded["message_id"], forwarded["root"]), (copy, root))

    async def test_a_forward_keeps_each_messages_true_author(self) -> None:
        """The owner's "yes" brings the workspace's proposal it answered; the
        copies keep who wrote each, so the proposal never becomes the owner's,
        and acting in the owner's name still needs the owner's own copy."""
        workspace = await self.chats.workspace()
        ws = await self.coordinator(workspace)
        ws_token = await self.token(ws)
        proposal = await self.call(ws_token, "post_message", text="Shall demo add dark mode?")
        yes = await self.owner_message(workspace, "yes")
        forwarded = await self.call(ws_token, "forward_to_project", project="demo", context_message_ids=[yes["id"]])
        copies = forwarded["forwarded_message_ids"]
        self.assertEqual([self.rows("SELECT author_kind, text FROM messages WHERE id = ?", (c,))[0] for c in copies],
                         [("agent", "Shall demo add dark mode?"), ("owner", "yes")])
        self.assertIn("owner's word", await self.refused(
            self.pc_token, "set_goal", message_id=copies[0], title="Dark mode", ends_at="2099-01-01T00:00:00Z"))
        self.assertTrue(proposal["message_id"])

    async def test_a_report_up_the_line_answers_what_came_down_and_was_taken(self) -> None:
        """ch 11 §16.2: the thread's message answers its delivered brief, in
        the same transaction; a hop not yet taken stays open."""
        brief = self.rows("SELECT id FROM hops WHERE kind = 'brief'")[0][0]
        await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="Also the footer.")
        follow = self.rows("SELECT id FROM hops WHERE kind = 'relay' AND from_role = 'project-coordinator'")[0][0]
        await self.kit.engine.write(lambda w: rows.set_hop_state(w, brief, "delivered"))     # the brief was taken
        await self.call(self.thread_token, "ask", to="coordinator", question="Which footer?")
        self.assertEqual(dict(self.rows("SELECT id, state FROM hops WHERE id IN (?, ?)", (brief, follow))),
                         {brief: "answered", follow: "sent"})

    async def test_a_hop_down_answers_no_question_sent_up(self) -> None:
        """An unrelated forward to a project doesn't answer its ask to the workspace:
        the workspace's real answer still goes as an answer to the ask."""
        workspace = await self.chats.workspace()
        ws_token = await self.token(await self.coordinator(workspace))
        await self.call(self.pc_token, "ask", to="workspace", question="Which repo holds the API?")
        [(ask,)] = self.rows("SELECT id FROM hops WHERE kind = 'ask' AND to_role = 'workspace-coordinator'")
        await self.kit.engine.write(lambda w: rows.set_hop_state(w, ask, "delivered"))
        said = await self.owner_message(workspace, "Unrelated: rename the demo README")
        await self.call(ws_token, "forward_to_project", project="demo", context_message_ids=[said["id"]])
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (ask,)), [("delivered",)])
        await self.call(ws_token, "forward_to_project", project="demo", note="xo-api holds it.")
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (ask,)), [("answered",)])
        self.assertEqual(self.rows("SELECT kind, cause FROM hops WHERE note = 'xo-api holds it.'"), [("answer", ask)])

    async def _ask_for_other_project(self) -> tuple[dict, dict, str, str]:
        """demo's coordinator hands the owner's message to the workspace for
        project "xc": the said message, the ask's result, the workspace
        session and its token."""
        said = await self.owner_message(self.chat, "Ask xc to build the composer")
        asked = await self.call(self.pc_token, "ask", to="workspace", question="Please have xc build this.",
                                context_message_ids=[said["id"]])
        workspace = await self.chats.workspace()
        ws = await self.coordinator(workspace)
        return said, asked, ws, await self.token(ws)

    async def test_an_ask_carries_the_owners_words_verbatim(self) -> None:
        said, asked, ws, _token = await self._ask_for_other_project()
        carried = json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?", (asked["hop_id"],))[0][0])
        self.assertEqual(carried[-1], said["id"])
        self.assertEqual({k for (k,) in self.rows(f"SELECT author_kind FROM messages WHERE id IN "
                                                   f"({','.join('?' * len(carried[:-1]))})", tuple(carried[:-1]))},
                         {"agent"} if carried[:-1] else set(), "anything before it is the agent message it answered")
        [(_wake_id, _priority, text)] = self.wakes(ws)
        self.assertIn("Ask xc to build the composer", text)
        self.assertIn(f'ask_id “{asked["hop_id"]}”', text)
        agent_said = await self.call(self.pc_token, "post_message", text="noted")
        again = await self.call(self.pc_token, "ask", to="workspace", question="q",
                                context_message_ids=[agent_said["message_id"]])
        self.assertTrue(again["asked"], "an agent's own message is a fine citation")

    async def test_work_for_another_project_goes_on_as_the_owners_words_and_the_asker_sees_it(self) -> None:
        said, asked, ws, ws_token = await self._ask_for_other_project()
        xc = await self.project("xc")
        forwarded = await self.call(ws_token, "forward_to_project", project="xc", ask_id=asked["hop_id"],
                                    context_message_ids=[said["id"]])
        [copy] = forwarded["forwarded_message_ids"]
        chat_id, author_kind, text, extra = self.rows("SELECT chat_id, author_kind, text, extra FROM messages "
                                                      "WHERE id = ?", (copy,))[0]
        self.assertEqual((chat_id, author_kind, text), (xc["id"], "owner", "Ask xc to build the composer"))
        self.assertEqual(json.loads(extra)["forwarded_from"], {"chat_id": self.chat["id"], "message_id": said["id"],
                                                               "via": ["demo", "workspace"],
                                                               "root": {"chat_id": self.chat["id"],
                                                                        "message_id": said["id"]}})
        kind, cause, via = self.rows("SELECT kind, cause, via FROM hops WHERE id = ?", (forwarded["hop_id"],))[0]
        self.assertEqual((kind, cause, json.loads(via)), ("forward", asked["hop_id"], ["project", "workspace"]))
        xc_wakes = self.wakes(await self.coordinator(xc))
        self.assertIn('trust="principal"', xc_wakes[-1][2])
        # the asking project: the ask answered by an answer hop caused by the forward, and XO's line
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (asked["hop_id"],)), [("answered",)])
        self.assertEqual(self.rows("SELECT kind, chat_id, to_session FROM hops WHERE cause = ?",
                                   (forwarded["hop_id"],)), [("answer", self.chat["id"], self.pc)])
        [(line, line_extra)] = self.rows("SELECT text, extra FROM messages WHERE chat_id = ? AND author_kind = "
                                         "'system' AND json_extract(extra, '$.passed_on') IS NOT NULL",
                                         (self.chat["id"],))
        self.assertEqual(line, "Passed to xc through the Workspace.")
        self.assertEqual(json.loads(line_extra)["passed_on"],
                         {"project": "xc", "ask_hop_id": asked["hop_id"], "forward_hop_id": forwarded["hop_id"],
                          "forwarded_message_ids": [copy]})
        self.assertIn("passed your ask", self.wakes(self.pc)[-1][2])
        # demo's hop list shows the chain: its ask, the forward to xc, the answer
        hops = await views.hops(self.chats, self.chat["id"], thread=None, after_seq=0, before_seq=None, limit=100)
        self.assertLessEqual({asked["hop_id"], forwarded["hop_id"]}, {h["id"] for h in hops})

    async def test_the_workspace_cites_only_what_the_ask_carried(self) -> None:
        said, asked, _ws, ws_token = await self._ask_for_other_project()
        await self.project("xc")
        other = await self.owner_message(self.chat, "Not handed over")
        self.assertIn("the ask carried", await self.refused(ws_token, "forward_to_project", project="xc",
                                                           ask_id=asked["hop_id"], context_message_ids=[other["id"]]))
        # without the ask, another chat's message is out of reach as before
        self.assertIn("can reach", await self.refused(ws_token, "forward_to_project", project="xc",
                                                      context_message_ids=[said["id"]]))
        self.assertIn("no ask", (await self.refused(ws_token, "forward_to_project", project="xc", ask_id="hop_nope",
                                                    note="x")).lower())
        await self.call(ws_token, "forward_to_project", project="xc", ask_id=asked["hop_id"],
                        context_message_ids=[said["id"]])
        self.assertIn("already", await self.refused(ws_token, "forward_to_project", project="xc",
                                                   ask_id=asked["hop_id"], context_message_ids=[said["id"]]))

    async def test_passing_an_ask_on_answers_no_other_projects_question(self) -> None:
        """The side bug: work handed on to xc, even as a note only, must not
        answer xc's own open question to the workspace."""
        _said, asked, _ws, ws_token = await self._ask_for_other_project()
        xc = await self.project("xc")
        xc_token = await self.token(await self.coordinator(xc))
        xc_ask = await self.call(xc_token, "ask", to="workspace", question="Which port does the API use?")
        await self.call(ws_token, "forward_to_project", project="xc", ask_id=asked["hop_id"],
                        note="demo wants the composer built.")
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (xc_ask["hop_id"],)), [("sent",)])
        answered = await self.call(ws_token, "forward_to_project", project="xc", ask_id=xc_ask["hop_id"],
                                   note="5002.")
        self.assertEqual(self.rows("SELECT kind, cause FROM hops WHERE id = ?", (answered["hop_id"],)),
                         [("answer", xc_ask["hop_id"])])
        self.assertEqual(self.rows("SELECT state FROM hops WHERE id = ?", (xc_ask["hop_id"],)), [("answered",)])

    async def test_every_call_is_one_transaction_with_its_comms_call_event(self) -> None:
        await self.call(self.thread_token, "ask", to="coordinator", question="q")
        [batch] = [b for b in self.commits.with_type("comms.call")
                   if any(e.type == "comms.call" and e.data["tool"] == "ask" for e in b)]
        self.assertEqual(sorted(e.type for e in batch), ["comms.call", "hop"])      # the brief wasn't taken yet
        call = next(e for e in batch if e.type == "comms.call")
        self.assertEqual((call.data["kind"], call.data["to"], call.data["ok"], call.session_id),
                         ("act", "coordinator", True, self.thread_session))
        self.assertNotIn("q", json.dumps(call.data).replace('"', " ").split())      # no bodies in the state log
        await self.refused(self.thread_token, "fetch_thread", thread_id="nope")
        failed = self.rows("SELECT data FROM events WHERE type = 'comms.call' ORDER BY seq DESC LIMIT 1")[0][0]
        self.assertEqual(json.loads(failed)["ok"], False)


class ThreadControlTests(CommsTestCase):
    """A coordinator steers, interrupts or stops a working thread (step 7)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        self.root = await self.owner_message(self.chat, "Fix the login page")
        started = await self.call(self.pc_token, "create_task", message_id=self.root["id"],
                                  title="Fix login", instructions="The form posts to the wrong URL.", **CHOICE)
        self.thread_session = started["session_id"]
        self.thread_token = await self.token(self.thread_session)

    async def running(self, origin: str, started_at: str = "2026-11-03T10:00:00Z") -> str:
        turn_id = f"turn_{origin}"
        await self.kit.engine.write(lambda w: w.execute(
            "INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
            "SELECT ?, id, epoch, ?, 'running', ? FROM sessions WHERE id = ?",
            (turn_id, origin, started_at, self.thread_session)))
        return turn_id

    def wake_meta(self, hop_id: str) -> tuple[str, dict]:
        priority, meta = self.rows("SELECT priority, meta FROM wakes WHERE id = ?", (f"deleg:{hop_id}",))[0]
        return priority, json.loads(meta)

    def controls(self) -> list[tuple[str, str | None]]:
        return [(json.loads(d)["action"], t) for d, t in self.rows(
            "SELECT data, turn_id FROM events WHERE type = 'thread.control' ORDER BY seq")]

    def notes(self) -> list[str]:
        return [r[0] for r in self.rows("SELECT text FROM messages WHERE thread_ts = ? AND author_kind = 'system' "
                                        "AND author_id = 'xo' AND text LIKE 'The project coordinator%' ORDER BY seq",
                                        (self.root["id"],))]

    async def test_next_is_the_default_and_queues_for_the_next_turn(self) -> None:
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="Also the footer.")
        self.assertNotIn("delivery", sent)
        priority, meta = self.wake_meta(sent["hop_id"])
        self.assertEqual((priority, meta.get("delivery")), ("next", None))

    async def test_steer_joins_the_running_turn_and_is_recorded_quietly(self) -> None:
        turn = await self.running("wake")
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="Also the footer.",
                               delivery="steer")
        self.assertEqual((sent["delivery"], sent["turn_running"]), ("steer", True))
        self.assertEqual(self.wake_meta(sent["hop_id"])[1]["delivery"], "add")
        self.assertEqual(self.controls(), [("steer", turn)])
        self.assertEqual(self.notes(), [])

    async def test_steer_with_no_turn_running_is_just_queued(self) -> None:
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="x", delivery="steer")
        self.assertFalse(sent["turn_running"])
        self.assertEqual(self.controls(), [])

    async def test_interrupt_is_said_on_the_thread_once_per_turn(self) -> None:
        turn = await self.running("wake")
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="Wrong file; stop.",
                               delivery="interrupt")
        priority, meta = self.wake_meta(sent["hop_id"])
        self.assertEqual((priority, meta["delivery"]), ("now", "now"))
        self.assertEqual(self.controls(), [("interrupt", turn)])
        self.assertEqual(self.notes(), ["The project coordinator interrupted this thread's running turn."])
        self.assertIn("already", await self.refused(self.pc_token, "message_thread", thread_id=self.root["id"],
                                                    note="again", delivery="interrupt"))

    async def test_the_owners_own_turn_is_interrupted_only_for_a_newer_owner_message(self) -> None:
        await self.running("person", started_at="2026-11-03T10:00:00Z")
        self.assertIn("owner's own message", await self.refused(
            self.pc_token, "message_thread", thread_id=self.root["id"], note="stop", delivery="interrupt"))
        steered = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"], note="x",
                                  delivery="steer")
        self.assertEqual(steered["delivery"], "steer")
        mine = await self.call(self.pc_token, "post_message", text="Interrupting it to do signup first.")
        await self.kit.engine.write(lambda w: w.execute("UPDATE messages SET created_at = '2026-11-03T11:00:00Z' "
                                                        "WHERE id = ?", (mine["message_id"],)))
        self.assertIn("owner's own message", await self.refused(
            self.pc_token, "message_thread", thread_id=self.root["id"], context_message_ids=[mine["message_id"]],
            delivery="interrupt"))                  # a newer message, but the agent's: not the owner's word
        newer = await self.owner_message(self.chat, "Actually, do the signup page first")
        await self.kit.engine.write(lambda w: w.execute("UPDATE messages SET created_at = '2026-11-03T11:00:00Z' "
                                                        "WHERE id = ?", (newer["id"],)))
        sent = await self.call(self.pc_token, "message_thread", thread_id=self.root["id"],
                               context_message_ids=[newer["id"]], delivery="interrupt")
        self.assertEqual(sent["delivery"], "interrupt")

    async def test_stop_records_who_and_why_and_keeps_the_owner_guard(self) -> None:
        await self.running("person")
        self.assertIn("owner's own message", await self.refused(self.pc_token, "stop_thread",
                                                                  thread_id=self.root["id"], reason="moving it"))
        await self.kit.engine.write(lambda w: w.execute("UPDATE turns SET origin = 'wake'"))
        stopped = await self.call(self.pc_token, "stop_thread", thread_id=self.root["id"], reason="moving it")
        self.assertEqual(stopped, {"thread_id": self.root["id"], "stopped": False})   # no process runs in this kit
        (data,) = [json.loads(r[0]) for r in self.rows("SELECT data FROM events WHERE type = 'thread.control'")]
        self.assertEqual((data["action"], data["by"], data["reason"]), ("stop", "project-coordinator", "moving it"))

    async def test_bad_delivery_and_count_are_refused(self) -> None:
        self.assertIn("delivery is one of", await self.refused(self.pc_token, "message_thread",
                                                              thread_id=self.root["id"], note="x", delivery="now"))
        self.assertIn("whole number", await self.refused(self.pc_token, "message_thread", thread_id=self.root["id"],
                                                         note="x", delivery="interrupt", confirm_stop_runs=0))

    async def test_a_thread_cannot_stop_or_steer(self) -> None:
        names = set(await self.tool_names(self.thread_token))
        self.assertFalse(names & {"stop_thread", "message_thread"})


class OwnerToolTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        root = await self.owner_message(self.chat, "Ship it")
        self.ts = root["id"]
        started = await self.call(self.pc_token, "create_task", message_id=self.ts, title="Ship",
                                  instructions="x", **CHOICE)
        self.thread = started["session_id"]
        self.token_ = await self.token(self.thread)

    async def test_a_blocking_ask_opens_an_item_wakes_no_coordinator_and_the_answer_comes_back(self) -> None:
        asked = await self.call(self.token_, "ask", to="founder", kind="approval",
                                title="Force-push the release branch", why="History needs fixing",
                                detail={"command": "git push --force origin release"}, blocking=True)
        item = self.rows("SELECT kind, risk, blocking, origin, thread_ts FROM review_items WHERE id = ?",
                         (asked["review_id"],))[0]
        self.assertEqual(item, ("approval", "destructive", 1, "agent", self.ts))       # computed, never claimed
        self.assertEqual(self.thread_rows(ts=self.ts), [("needs_approval",)])
        self.assertEqual(self.rows("SELECT count(*) FROM hops WHERE kind = 'ask'"), [(0,)])
        self.assertNotIn(f"ask:{asked['review_id']}", [w[0] for w in self.wakes(self.pc)])
        decided = await self.queue.decide(asked["review_id"], _request("approve", note="go"))
        self.assertEqual(decided["state"], "decided")
        text = [w[2] for w in self.wakes(self.thread) if w[0].startswith("review:")][0]
        self.assertIn('<wake reason="review-answered"', text)
        self.assertIn('decided-by="owner"', text)
        self.assertEqual(self.thread_rows(ts=self.ts), [("working",)])
        call = json.loads(self.rows("SELECT data FROM events WHERE type = 'comms.call' AND "
                                    "json_extract(data, '$.tool') = 'ask'")[0][0])
        self.assertTrue(call["blocking"])

    async def test_an_ask_with_nothing_to_judge_has_no_risk_and_a_question_takes_its_options(self) -> None:
        asked = await self.call(self.token_, "ask", to="founder",
                                kind="question", title="SES or Postmark?", why="email",
                                options=[{"id": "ses", "label": "SES"}, {"id": "pm", "label": "Postmark"}],
                                recommended="pm")
        self.assertEqual(self.rows("SELECT risk, blocking FROM review_items WHERE id = ?", (asked["review_id"],)),
                         [(None, 0)])
        self.assertEqual(self.thread_rows(ts=self.ts), [("working",)])
        await self.queue.decide(asked["review_id"], _request("answer", option="Postmark"))
        text = [w[2] for w in self.wakes(self.thread) if w[0].startswith("review:")][0]
        self.assertIn("Postmark", text)

    async def test_only_the_asker_withdraws_and_coordinators_annotate_never_decide(self) -> None:
        asked = await self.call(self.token_, "ask", to="founder", kind="action", title="Log in to npm", why="publish")
        self.assertIn("can reach", await self.refused(self.pc_token, "withdraw_ask", review_id=asked["review_id"],
                                                       reason="mine now"))
        await self.call(self.pc_token, "annotate_review", review_id=asked["review_id"], note="Use the team account.")
        listed = await self.call(self.pc_token, "list_review")
        self.assertEqual([i["review_id"] for i in listed["items"]], [asked["review_id"]])
        withdrawn = await self.call(self.token_, "withdraw_ask", review_id=asked["review_id"], reason="done myself")
        self.assertEqual(withdrawn["state"], "withdrawn")
        notes = json.loads(self.rows("SELECT annotations FROM review_items WHERE id = ?", (asked["review_id"],))[0][0])
        self.assertEqual([(n["by"], n["note"]) for n in notes], [("coordinator", "Use the team account."),
                                                                  ("agent", "done myself")])
        self.assertNotIn("decide_review", tools.TOOLS)

    async def test_proposing_a_project_opens_an_item_and_creates_nothing(self) -> None:
        workspace = await self.chats.workspace()
        ws_token = await self.token(await self.coordinator(workspace))
        said = await self.owner_message(workspace, "Build a status page")
        proposed = await self.call(ws_token, "propose_project", name="status-page", purpose="A public status page",
                                   why_new="No project serves it", context_message_ids=[said["id"]])
        self.assertEqual(self.rows("SELECT kind, risk FROM review_items WHERE id = ?", (proposed["review_id"],)),
                         [("create_project", "notable")])
        self.assertFalse((self.kit.projects / "status-page").exists())
        self.assertIn(("system", "No project fits this, so a new one, “status-page”, was proposed; only you can "
                                 "create it."),
                      self.rows("SELECT author_kind, text FROM messages WHERE chat_id = ?", (workspace["id"],)))
        for name, code in (("demo", "already"), ("DEMO", "already"), ("../x", "folder name"), (".hidden", "folder")):
            with self.subTest(name):
                self.assertIn(code, await self.refused(ws_token, "propose_project", name=name, purpose="p",
                                                       why_new="w", context_message_ids=[said["id"]]))


class ConversationHookTests(OwnerToolTests):
    """ch 15 §5.2: the conversation's part of an item, for any item a thread's
    agent raises, not only an ask. It wakes no one (w5-w7-design W5): the
    coordinator reads it at its next turn (``test_storm_tasks``)."""

    async def open(self, *, kind: str = "permission", origin: str = "cli", blocking: bool = True,
                   thread: bool = True) -> str:
        from services.cowork_agent.storm.review.items import ItemSpec
        return await self.kit.engine.write(lambda w: self.queue.open_item(w, ItemSpec(
            kind=kind, title="Run `npm test`", origin=origin, blocking=blocking, session_id=self.thread,
            chat_id=self.chat["id"], thread_ts=self.ts if thread else None)))

    async def test_a_cli_permission_from_a_thread_blocks_it_and_wakes_no_one(self) -> None:
        before = self.wakes(self.pc)
        await self.open()
        self.assertEqual(self.rows("SELECT count(*) FROM hops WHERE kind = 'ask'"), [(0,)])
        self.assertEqual(self.wakes(self.pc), before)
        self.assertEqual(self.thread_rows(), [("needs_approval",)])

    async def test_the_coordinators_note_leaves_the_item_to_the_owner(self) -> None:
        item = await self.open()
        before = self.rows("SELECT updated_at FROM threads")[0][0]
        self.kit.clock.advance(5)
        await self.call(self.pc_token, "message_thread", thread_id=self.ts, note="Run it; the owner will allow it.")
        self.assertEqual(self.rows("SELECT kind FROM hops WHERE from_session = ?", (self.pc,))[-1:], [("relay",)])
        self.assertEqual(self.rows("SELECT state FROM review_items WHERE id = ?", (item,)), [("open",)])
        await self.call(await self.token(self.thread), "reply", text="Ran it.")           # a thread message
        self.assertGreater(self.rows("SELECT updated_at FROM threads")[0][0], before)     # its activity moves

    async def test_closing_one_item_keeps_the_thread_blocked_while_another_is_open(self) -> None:
        first, second = await self.open(), await self.open()
        await self.kit.engine.write(lambda w: self.queue.withdraw(w, first, "withdrawn"))
        self.assertEqual(self.thread_rows(), [("needs_approval",)])
        await self.kit.engine.write(lambda w: self.queue.withdraw(w, second, "withdrawn"))
        self.assertEqual(self.thread_rows(), [("working",)])

    async def test_xos_own_items_wake_no_one_and_an_item_without_a_coordinator_still_opens(self) -> None:
        await self.open(kind="suggestion", origin="xo", blocking=False)
        self.assertEqual(self.rows("SELECT count(*) FROM hops WHERE kind = 'ask'"), [(0,)])
        await self.kit.engine.write(lambda w: w.execute("UPDATE sessions SET retired_at = ? WHERE id = ?",
                                                        (w.now, self.pc)))
        item = await self.open()
        self.assertEqual(self.rows("SELECT count(*) FROM hops WHERE cause = ?", (item,)), [(0,)])
        self.assertEqual(self.rows("SELECT state FROM review_items WHERE id = ?", (item,)), [("open",)])

    async def test_a_confirmed_pause_relays_to_the_coordinator(self) -> None:
        item = await self.open(kind="suggestion", origin="xo", blocking=False)
        await self.queue.decide(item, _request("approve"))
        relay = self.rows("SELECT from_role, to_session, cause, note FROM hops WHERE kind = 'relay'")[0]
        self.assertEqual(relay[:3], ("xo", self.pc, item))
        self.assertIn("start a fresh thread", relay[3])

    async def test_an_agent_withdraws_only_its_own_asks(self) -> None:
        permission = await self.open()
        self.assertIn("can reach", await self.refused(self.token_, "withdraw_ask", review_id=permission,
                                                       reason="moot"))
        self.assertEqual(self.rows("SELECT state FROM review_items WHERE id = ?", (permission,)), [("open",)])


class FenceTests(OwnerToolTests):
    async def test_a_file_write_is_refused_once_a_newer_process_attached(self) -> None:
        await self.kit.engine.write(lambda w: w.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ?",
                                                        (self.pc,)))
        stale = await self.rpc(self.pc_token, "tools/call", {"name": "update_memory", "arguments": {
            "path": "MEMORY.md", "content": "- x", "if_version": "new"}})
        self.assertEqual(stale.status_code, 409)
        self.assertFalse((memory.folder(self.chat["id"]) / "MEMORY.md").exists())

    async def test_params_must_be_an_object(self) -> None:
        for params in ([1], "x", 3):
            with self.subTest(params=params):
                bad = await self.http.post(tools.PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                             "params": params},
                                           headers={"Authorization": f"Bearer {self.token_}"})
                self.assertEqual((bad.status_code, bad.json()["error"]["code"]), (200, -32600))


class RuntimeToolTests(OwnerToolTests):
    """``manage_runtime``: install and update start a job at once; uninstall
    opens an approval, only the owner's approve starts it, and the
    coordinator is told how it ended."""

    async def asyncSetUp(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        await super().asyncSetUp()
        commands = {"install": {}, "update": {}, "uninstall": {"keeps": ["~/.codex"]}}
        self.rt = SimpleNamespace(name="codex", package="codex", spec=SimpleNamespace(title="Codex"),
                                  command=commands.get)

        async def follow(heartbeat_s):
            return
            yield
        job = SimpleNamespace(as_dict=lambda: {"id": "j1", "state": "running"}, follow=follow, status="done",
                              events=[{"type": "done"}])
        self.start = mock.AsyncMock(return_value=job)
        self.in_use = mock.Mock(return_value=[])
        runtimes = "services.cowork_agent.storm.comms.runtimes"
        for target, value in (("jobs.start", self.start), ("jobs.in_use", self.in_use),
                              ("registry.get", lambda name: self.rt)):
            patcher = mock.patch(f"{runtimes}.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def approve(self, review_id: str) -> str:
        """Approve ``review_id``; what XO then relayed to the coordinator."""
        import asyncio

        await self.queue.decide(review_id, _request("approve"))
        await asyncio.gather(*self.chats._tasks)
        return self.rows("SELECT note FROM hops WHERE kind = 'relay' AND from_role = 'xo' AND cause = ?",
                         (review_id,))[0][0]

    async def test_install_starts_the_job_at_once(self) -> None:
        started = await self.call(self.pc_token, "manage_runtime", runtime="codex", action="install")
        self.assertEqual(started["job"], {"id": "j1", "state": "running"})
        self.start.assert_awaited_once_with(self.rt, "install", by=self.pc)
        self.assertEqual(self.rows("SELECT count(*) FROM review_items"), [(0,)])

    async def test_uninstall_only_asks_and_the_owners_approve_starts_it(self) -> None:
        asked = await self.call(self.pc_token, "manage_runtime", runtime="codex", action="uninstall")
        self.start.assert_not_awaited()
        self.assertEqual(self.rows("SELECT kind, risk, state FROM review_items WHERE id = ?", (asked["review_id"],)),
                         [("approval", "notable", "open")])
        self.assertIn("finished", await self.approve(asked["review_id"]))
        self.start.assert_awaited_once_with(self.rt, "uninstall", force=False, may_stop=frozenset(), by="founder")

    async def test_uninstall_with_sessions_running_needs_force(self) -> None:
        self.in_use.return_value = ["s1"]
        self.assertIn("force", await self.refused(self.pc_token, "manage_runtime", runtime="codex",
                                                  action="uninstall"))
        asked = await self.call(self.pc_token, "manage_runtime", runtime="codex", action="uninstall", force=True)
        await self.approve(asked["review_id"])
        self.start.assert_awaited_once_with(self.rt, "uninstall", force=True, may_stop=frozenset({"s1"}),
                                            by="founder")

    async def test_a_refused_uninstall_is_told_to_the_coordinator(self) -> None:
        from services.runtime_lifecycle.contract import LifecycleError

        self.start.side_effect = LifecycleError("job_running", "a codex job is running", 409)
        asked = await self.call(self.pc_token, "manage_runtime", runtime="codex", action="uninstall")
        self.assertIn("a codex job is running", await self.approve(asked["review_id"]))

    async def test_an_ask_cannot_forge_a_runtime_action(self) -> None:
        self.assertIn("detail holds only", await self.refused(
            self.token_, "ask", to="founder", kind="approval", title="Uninstall Codex", why="x",
            detail={"runtime_action": {"runtime": "codex", "action": "uninstall"}}))


class WorkToolTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        root = await self.owner_message(self.chat, "Write docs")
        started = await self.call(self.pc_token, "create_task", message_id=root["id"], title="Docs",
                                  instructions="x", **CHOICE)
        self.ts = root["id"]
        self.thread_token = await self.token(started["session_id"])

    async def test_a_memory_file_that_isnt_utf8_still_reads_lists_and_writes(self) -> None:
        target = memory.folder(self.chat["id"]) / "notes.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"caf\xe9\n")                                    # a hand edit in Latin-1
        listed = await self.call(self.pc_token, "read_memory")                 # the index lists the files
        read = await self.call(self.pc_token, "read_memory", path="notes.md")
        self.assertEqual(read["content"], "caf\ufffd\n")
        self.assertEqual([f["version"] for f in listed["files"] if f["path"] == "notes.md"], [read["version"]])
        await self.call(self.pc_token, "update_memory", path="notes.md", content="café\n", if_version=read["version"])

    async def test_memory_is_compare_and_set_and_refuses_secrets(self) -> None:
        first = await self.call(self.pc_token, "update_memory", path="MEMORY.md", content="- [Style](style.md) — terse",
                                if_version="new")
        self.assertIn(first["version"], (await self.call(self.thread_token, "read_memory"))["version"])
        stale = await self.refused(self.pc_token, "update_memory", path="MEMORY.md", content="x", if_version="new")
        self.assertIn("changed since you read it", stale)
        self.assertIn("never holds credentials", await self.refused(
            self.pc_token, "update_memory", path="keys.md", content="token sk-ant-abcdefghijklmnop", if_version="new"))
        self.assertEqual(self.rows("SELECT path, version, updated_by_session FROM memory_versions"),
                         [("MEMORY.md", first["version"], self.pc)])
        on_disk = memory.folder(self.chat["id"]) / "MEMORY.md"
        self.assertEqual(on_disk.read_text(), "- [Style](style.md) — terse")
        self.assertNotIn("update_memory", await self.tool_names(self.thread_token))

    async def test_todos_go_through_the_todo_store_as_the_session_and_its_agent(self) -> None:
        added = await self.call(self.thread_token, "add_todo", content="Write the README")
        await self.call(self.thread_token, "update_todo", todo_id=added["todo_id"], status="in_progress")
        document = json.loads((self.kit.projects / "demo" / ".xo" / "todos.json").read_text())
        [(session_id, entry)] = document["sessions"].items()
        self.assertEqual((entry["runtime"], entry["todos"][0]["status"]), ("claude_code", "in_progress"))
        self.assertTrue(session_id.startswith("cse_"))
        listed = await self.call(self.pc_token, "list_todos")
        self.assertEqual([t["id"] for t in listed["todos"]], [added["todo_id"]])
        self.assertIn("no todo", (await self.refused(self.thread_token, "update_todo", todo_id="nope",
                                                     status="completed")).lower())

    async def test_sharing_points_at_files_in_the_sessions_own_folder(self) -> None:
        (self.kit.projects / "demo" / "notes.md").write_text("# Notes")
        shared = await self.call(self.thread_token, "share_files", paths=["notes.md"], caption="the notes")
        self.assertEqual(shared["shared"], [{"path": "notes.md", "name": "notes.md", "type": "text/markdown",
                                             "bytes": 7}])
        outputs = json.loads(self.rows("SELECT outputs FROM threads WHERE ts = ?", (self.ts,))[0][0])
        self.assertEqual([o["path"] for o in outputs], ["notes.md"])
        self.assertEqual(json.loads(self.rows("SELECT data FROM events WHERE type = 'share'")[0][0])["caption"],
                         "the notes")
        (self.kit.root / "secret.txt").write_text("x")
        (self.kit.projects / "demo" / "link").symlink_to(self.kit.root / "secret.txt")
        for path in ("../../secret.txt", "link"):
            with self.subTest(path):
                self.assertIn("isn't inside", await self.refused(self.thread_token, "share_files", paths=[path]))

    async def test_reads_and_thread_edits(self) -> None:
        await self.call(self.thread_token, "reply", text="Done: README written.")
        await self.call(self.thread_token, "update_status", text="✓ Write README")
        await self.call(self.thread_token, "rename_thread", title="README")
        await self.call(self.thread_token, "set_thread_label", label="docs")
        fetched = await self.call(self.pc_token, "fetch_thread", thread_id=self.ts)
        self.assertEqual((fetched["title"], fetched["label"], fetched["status"]), ("README", "docs", "✓ Write README"))
        self.assertEqual([m["text"] for m in fetched["messages"]][-1], "Done: README written.")
        listed = await self.call(self.pc_token, "list_thread_sessions")
        self.assertEqual([t["thread_id"] for t in listed["threads"]], [self.ts])
        timeline = await self.call(self.pc_token, "fetch_timeline")
        self.assertEqual([m["text"] for m in timeline["messages"]], ["Write docs"])
        page = await self.call(self.pc_token, "fetch_messages", thread_id=self.ts, limit=1)
        self.assertTrue(page["has_more"])
        earlier = await self.call(self.pc_token, "fetch_messages", thread_id=self.ts, before=page["messages"][0]["id"])
        self.assertTrue(earlier["messages"])
        cleared = await self.call(self.thread_token, "set_thread_label", label=None)
        self.assertIsNone(cleared["label"])

    async def test_a_coordinator_searches_its_chats_messages_newest_first(self) -> None:
        await self.call(self.thread_token, "reply", text="The staging URL is staging.example.test.")
        await self.owner_message(self.chat, "Use the STAGING url for the demo, not 100%_live.")
        long = await self.owner_message(self.chat, "a " * 400 + "Launch on March 3." + " b" * 400)
        found = await self.call(self.pc_token, "search_messages", query="staging url")
        self.assertEqual([m["text"] for m in found["messages"]],     # every word, any case, timeline and threads
                         ["Use the STAGING url for the demo, not 100%_live.", "The staging URL is staging.example.test."])
        self.assertEqual(found["messages"][1]["thread_ts"], self.ts)
        self.assertFalse(found["has_more"])
        in_thread = await self.call(self.pc_token, "search_messages", query="staging", thread_id=self.ts)
        self.assertEqual([m["thread_ts"] for m in in_thread["messages"]], [self.ts])
        self.assertTrue((await self.call(self.pc_token, "search_messages", query="url", limit=1))["has_more"])
        # LIKE's own wildcards are only text: "%_" matches the one message that holds it
        self.assertEqual(len((await self.call(self.pc_token, "search_messages", query="100%_"))["messages"]), 1)
        self.assertEqual((await self.call(self.pc_token, "search_messages", query="0%l"))["messages"], [])
        [excerpt] = (await self.call(self.pc_token, "search_messages", query="march"))["messages"]
        self.assertEqual(excerpt["id"], long["id"])
        self.assertIn("Launch on March 3.", excerpt["text"])
        self.assertTrue(excerpt["text"].startswith("…") and excerpt["text"].endswith("…"))
        self.assertLess(len(excerpt["text"]), 310)
        self.assertIn("at most 8 words", await self.refused(self.pc_token, "search_messages",
                                                            query=" ".join(f"w{i}" for i in range(9))))
        self.assertIn("no thread", await self.refused(self.pc_token, "search_messages", query="x",
                                                      thread_id="cmsg_nope"))

    async def test_the_workspace_reads_every_project(self) -> None:
        (self.kit.projects / "other").mkdir()
        ws_token = await self.token(await self.coordinator(await self.chats.workspace()))
        listed = await self.call(ws_token, "list_projects")
        self.assertEqual([p["project"] for p in listed["projects"]], ["demo", "other"])
        self.assertEqual([t["title"] for t in listed["projects"][0]["open_threads"]], ["Docs"])
        card = await self.call(ws_token, "fetch_project_card", project="demo")
        self.assertEqual([t["thread_id"] for t in card["threads"]], [self.ts])


def _wake(wake_id: str, text: str):
    return Wake(id=wake_id, text=text, priority="now", reason="message", origin="person")


def _request(decision: str, **kw):
    import uuid

    from services.cowork_agent.storm.review.decisions import Request
    return Request(decision=decision, idempotency_key=uuid.uuid4().hex, **kw)


class ChatIdentityTests(CommsTestCase):
    async def test_a_projects_chat_id_is_assigned_once_and_survives_the_pid_and_a_rename(self) -> None:
        await self.boot()
        folder = self.kit.projects / "app"
        folder.mkdir()
        first = await self.chats.project("app")
        self.assertEqual((first["project_pid"], first["project"]), ("app", "app"))   # no pid yet: the folder
        (folder / ".xo").mkdir()
        (folder / ".xo" / "project.json").write_text(json.dumps({"pid": "pid-1", "name": "app"}))
        with_pid = await self.chats.project("app")
        self.assertEqual((with_pid["id"], with_pid["project_pid"]), (first["id"], "pid-1"))
        folder.rename(self.kit.projects / "renamed")
        renamed = await self.chats.project("renamed")
        self.assertEqual((renamed["id"], renamed["project"]), (first["id"], "renamed"))
        self.assertEqual(self.rows("SELECT count(*) FROM chats WHERE kind = 'project'"), [(1,)])
        with self.assertRaises(ChatRefused):
            await self.chats.project("missing")

    async def test_a_copied_project_gets_its_own_chat(self) -> None:
        await self.boot()
        for name in ("app", "app-copy"):                     # `cp -r app app-copy` keeps .xo/project.json
            (self.kit.projects / name / ".xo").mkdir(parents=True)
            (self.kit.projects / name / ".xo" / "project.json").write_text(json.dumps({"pid": "pid-1"}))
        original = await self.chats.project("app")
        copy = await self.chats.project("app-copy")
        self.assertNotEqual(original["id"], copy["id"])
        self.assertEqual(((await self.chats.project("app"))["project"], copy["project_pid"]), ("app", "app-copy"))


class SchemaLimitTests(unittest.TestCase):
    """Every limit a handler checks is stated in its tool's schema: live,
    claude met three limits it couldn't see and had to retry."""

    READS = re.compile(r'a\.(text|ids)\(t\.args, "(\w+)"[^)]*?(?:limit=([\w.]+))?\)')

    def test_every_tool_takes_effort_in_one_shape(self) -> None:
        from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN
        taking = sorted(tool for tool, (_k, _d, schema) in tools.TOOLS.items() if "effort" in schema["properties"])
        self.assertEqual(taking, ["change_thread_setup", "continue_thread", "create_job", "create_task"])
        for tool in taking:
            with self.subTest(tool=tool):
                prop = tools.TOOLS[tool][2]["properties"]["effort"]
                self.assertEqual((prop.get("pattern"), prop.get("maxLength")), (EFFORT_ID_PATTERN, EFFORT_ID_MAX))

    def test_each_argument_states_the_limit_its_handler_checks(self) -> None:
        import inspect

        from services.cowork_agent.storm.comms import args as comms_args
        from services.cowork_agent.storm.comms import owner, talk, work
        from services.cowork_agent.storm.comms.handlers import HANDLERS
        # The functions a handler hands its arguments to, each read the same way.
        parts = {"ask": (owner._to_founder, talk.to_coordinator, talk.to_workspace), "set_goal": (work._close_goal,)}
        checked = 0
        # A handler the workspace also runs in a project is read as itself (``workspace.wrap``).
        for tool, part in ((tool, inspect.unwrap(p)) for tool, h in HANDLERS.items()
                           for p in (h, *parts.get(tool, ()))):
            props = tools.TOOLS[tool][2]["properties"]
            for reader, key, limit in self.READS.findall(inspect.getsource(part)):
                expected = (eval(limit, part.__globals__) if limit         # noqa: S307 - a constant's name
                            else comms_args.TEXT_MAX)
                stated = props[key].get("maxLength" if reader == "text" else "maxItems")
                with self.subTest(tool=tool, argument=key):
                    self.assertEqual(stated, expected)
                checked += 1
        self.assertGreater(checked, 50)
        self.assertEqual(tools.MEMORY_VERSION_MAX, memory.VERSION_HEX)


class WorkspaceRequestTests(CommsTestCase):
    """The owner's requests the workspace forwards (``chats/requests.py``):
    opened only by the owner's own words, told back once per outcome, never
    touching the hops' own states nor a thread's call."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        self.workspace = await self.chats.workspace()
        self.ws = await self.coordinator(self.workspace)
        self.ws_token = await self.token(self.ws)

    async def _forward(self, text: str = "In demo, add dark mode") -> tuple[dict, dict]:
        said = await self.owner_message(self.workspace, text)
        forwarded = await self.call(self.ws_token, "forward_to_project", project="demo",
                                    context_message_ids=[said["id"]], ack="Sent to demo for dark mode.")
        return said, forwarded

    async def _thread(self, forwarded: dict) -> str:
        """The project's coordinator starts a thread on the copy; the thread's token."""
        [copy] = forwarded["forwarded_message_ids"]
        started = await self.call(self.pc_token, "create_task", message_id=copy, title="Dark mode",
                                  instructions="x", **CHOICE)
        return await self.token(started["session_id"])

    def told(self) -> list[tuple[str, str, str]]:
        return [w for w in self.wakes(self.ws) if w[0].startswith("wsreq:")]

    async def test_a_relay_between_projects_opens_no_request_and_posts_nothing_here(self) -> None:
        said = await self.owner_message(self.chat, "Ask xc to build the composer")
        await self.project("xc")
        asked = await self.call(self.pc_token, "ask", to="workspace", question="Please have xc build this.",
                                context_message_ids=[said["id"]])
        carried = json.loads(self.rows("SELECT message_ids FROM hops WHERE id = ?", (asked["hop_id"],))[0][0])
        sent = await self.call(self.ws_token, "forward_to_project", project="xc", ask_id=asked["hop_id"],
                               context_message_ids=carried, ack="should not post")
        self.assertNotIn("request_id", sent)
        self.assertEqual(self.rows("SELECT count(*) FROM workspace_requests"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM messages WHERE chat_id = ? AND author_kind = 'agent'",
                                   (self.workspace["id"],)), [(0,)])

    async def test_a_projects_ask_to_the_workspace_leaves_the_request_open(self) -> None:
        said, forwarded = await self._forward()
        self.assertEqual(forwarded["request_id"], forwarded["hop_id"])
        self.assertEqual(self.rows("SELECT state, message_id FROM workspace_requests"), [("open", said["id"])])
        self.assertEqual(self.rows("SELECT author_kind, text FROM messages WHERE chat_id = ? AND author_kind = "
                                   "'agent'", (self.workspace["id"],)), [("agent", "Sent to demo for dark mode.")])
        await self.kit.engine.write(lambda w: rows.set_hop_state(w, forwarded["hop_id"], "delivered"))
        await self.call(self.pc_token, "ask", to="workspace", question="Dark or high-contrast?",
                        context_message_ids=forwarded["forwarded_message_ids"])
        self.assertEqual(self.rows("SELECT state FROM workspace_requests"), [("open",)])
        self.assertEqual(self.told(), [])

    async def test_a_result_tells_the_workspace_once_and_still_wakes_the_project(self) -> None:
        said, forwarded = await self._forward()
        thread_token = await self._thread(forwarded)
        [(ts,)] = self.rows("SELECT thread_ts FROM workspace_request_threads")
        before = len(self.wakes(self.pc))
        done = await self.call(thread_token, "submit_result", summary="Dark mode added.")
        again = await self.call(thread_token, "submit_result", summary="Dark mode added.")
        self.assertEqual(again["result_id"], done["result_id"])
        [(wake_id, priority, text)] = self.told()
        self.assertEqual((wake_id, priority), (f"wsreq:{forwarded['hop_id']}:done:{done['result_id']}", "later"))
        self.assertIn("In demo, add dark mode", text)
        self.assertGreater(len(self.wakes(self.pc)), before, "the project's coordinator is woken as before")
        self.assertEqual(self.rows("SELECT state FROM workspace_requests"), [("done",)])
        self.assertEqual(self.rows("SELECT from_role, from_session, state FROM hops WHERE wake_id = ?", (wake_id,)),
                         [("xo", None, "sent")])
        state = await self.call(self.ws_token, "read_state")
        [request] = state["requests"]
        self.assertEqual((request["state"], request["owner_message_id"]), ("done", said["id"]))
        self.assertEqual(request["threads"][0]["task"]["latest_result"]["summary"], "Dark mode added.")
        self.assertEqual((await self.call(self.ws_token, "fetch_thread", thread_id=ts))["thread_id"], ts)
        other = await self.owner_message(self.chat, "Something else")
        await self.call(self.pc_token, "create_task", message_id=other["id"], title="Other", instructions="x",
                        **CHOICE)
        self.assertIn("serves none", await self.refused(self.ws_token, "fetch_thread", thread_id=other["id"]))

    async def test_a_stopped_workspace_never_fails_a_threads_result(self) -> None:
        from services.cowork_agent.storm.records import intents
        _said, forwarded = await self._forward()
        thread_token = await self._thread(forwarded)
        await self.kit.engine.write(lambda w: intents.set_intent(w, scope="session", scope_id=self.ws, key="run",
                                                                 value="stopped"))
        await self.call(thread_token, "submit_result", summary="Dark mode added.")
        self.assertEqual(self.told(), [])
        self.assertEqual(self.rows("SELECT state FROM workspace_requests"), [("done",)])
        self.assertEqual(self.rows("SELECT count(*) FROM hops WHERE wake_id LIKE 'wsreq:%'"), [(1,)],
                         "the status is kept for its next turn's read_state")


def _models(prefix: str, n: int, *, efforts: tuple[str, ...] = ("low", "high")) -> list:
    from services.cowork_agent.adapters.contract import EffortOption, ModelInfo
    return [ModelInfo(id=f"{prefix}-{i}", name=f"{prefix.title()} {i}", effort_options=EffortOption.plain(*efforts),
                      is_default=i == 0) for i in range(n)]


class _ListingChats:
    """Just what ``calls.tool_list`` may read: the runtimes and the policy, never a catalog."""

    def __init__(self, catalogs: dict, preferences: str | None = None) -> None:
        self.catalogs, self.preferences, self.reads = catalogs, preferences, 0

    async def chat(self, chat_id: str) -> dict:
        return {"id": chat_id, "project": "demo"}

    async def thread_agents(self, chat) -> list[str]:
        return list(self.catalogs)

    async def runtime_policy(self, chat):
        from types import SimpleNamespace
        return SimpleNamespace(preferences=self.preferences)

    async def catalog(self, agent: str, purpose: str, *, bounded: bool = False):
        self.reads += 1
        return self.catalogs[agent]


class FixedListingTests(unittest.IsolatedAsyncioTestCase):
    async def create_task(self, chats: _ListingChats) -> dict:
        from services.cowork_agent.storm.comms import calls
        caller = calls.Caller(session_id="s", role="project-coordinator", epoch=1, agent="a", chat_id="c",
                              thread_ts=None, cwd="/tmp")
        return next(t for t in await calls.tool_list(chats, caller) if t["name"] == "create_task")

    async def test_create_task_description_is_fixed_size(self) -> None:
        from services.cowork_agent.storm.engine.catalog import Catalog
        small = _ListingChats({f"a{i}": Catalog.of(f"a{i}", _models(f"a{i}", 3)) for i in range(2)})
        large = _ListingChats({f"b{i}": Catalog.of(f"b{i}", _models(f"b{i}", 15, efforts=("low", "medium", "high")))
                               for i in range(5)})
        one, other = await self.create_task(small), await self.create_task(large)
        self.assertEqual(one["description"].replace("a0 (default), a1", "…"),
                         other["description"].replace("b0 (default), b1, b2, b3, b4", "…"))
        self.assertEqual(one["inputSchema"], other["inputSchema"])
        props, required = one["inputSchema"]["properties"], one["inputSchema"]["required"]
        for name in ("agent", "model"):
            self.assertEqual(props[name], {"type": "string", "maxLength": tools.WORD_MAX})
        self.assertNotIn("enum", props["effort"])
        self.assertEqual(required, ["message_id", "title", "instructions"])
        self.assertEqual((small.reads, large.reads), (0, 0))

    async def test_create_task_keeps_preferences(self) -> None:
        from services.cowork_agent.storm.engine.catalog import Catalog
        chats = _ListingChats({"a": Catalog.of("a", _models("a", 1)), "b": Catalog.of("b", _models("b", 1))},
                              preferences="Refactors on b.")
        description = (await self.create_task(chats))["description"]
        self.assertIn("Runtimes now: a (default), b. The owner's preferences: Refactors on b. Call list_models(agent)",
                      description)


class LiveCatalogTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc_token = await self.token(await self.coordinator(self.chat))
        self.root = await self.owner_message(self.chat, "Fix the login page")

    def spec(self, session_id: str) -> dict:
        return json.loads(self.rows("SELECT spec FROM sessions WHERE id = ?", (session_id,))[0][0])

    async def test_tool_list_reads_no_catalog(self) -> None:
        from unittest import mock
        from services.cowork_agent.storm import chats as storm_chats
        runtime = self.kit.engine.runtime(AGENT)
        with mock.patch.object(storm_chats, "read_catalog", side_effect=AssertionError("a catalog was read")), \
                mock.patch.object(type(runtime), "models", side_effect=AssertionError("models() was called")):
            listed = (await self.rpc(self.pc_token, "tools/list")).json()["result"]["tools"]
        [tool] = [t for t in listed if t["name"] == "create_task"]
        self.assertIn(f"Runtimes now: {AGENT} (default).", tool["description"])

    async def test_create_task_refuses_other_runtimes_model(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        other = SimpleNamespace(name="codex", models=mock.AsyncMock(return_value=_models("gpt", 3)))

        async def choose(chat, wanted, purpose):
            return wanted, other, None
        with mock.patch.object(self.chats, "choose_runtime", choose):
            said = await self.refused(self.pc_token, "create_task", message_id=self.root["id"], title="T",
                                      instructions="x", agent="codex", model="opus", effort="high")
            self.assertIn("gpt-0, gpt-1, gpt-2", said)
            self.assertIn("opus", said)
            effort = await self.refused(self.pc_token, "create_task", message_id=self.root["id"], title="T",
                                        instructions="x", agent="codex", model="gpt-1", effort="max")
            self.assertIn("low, high", effort)
        self.assertEqual(self.rows("SELECT count(*) FROM threads"), [(0,)])

    async def test_create_task_without_model_runs_cli_default(self) -> None:
        started = await self.call(self.pc_token, "create_task", message_id=self.root["id"], title="T",
                                  instructions="x")
        self.assertIsNone(self.spec(started["session_id"])["model"])
        self.assertNotIn("note", started)

    async def test_create_task_catalog_unreadable_runs_default(self) -> None:
        from unittest import mock
        from services.cowork_agent.storm import chats as storm_chats

        async def unreadable(runtime, catalogs=None):
            raise ChatRefused("runtime_unavailable", f"{runtime.name}'s models can't be read now (gone)", status=503)
        with mock.patch.object(storm_chats, "read_catalog", unreadable):
            started = await self.call(self.pc_token, "create_task", message_id=self.root["id"], title="T",
                                      instructions="x", **CHOICE)
        self.assertIsNone(self.spec(started["session_id"])["model"])
        self.assertEqual(started["note"], f"{AGENT}'s models can't be read now (gone), {storm_chats.ON_DEFAULT}.")

    async def test_list_models_one_runtime(self) -> None:
        from unittest import mock
        from services.cowork_agent.adapters.contract import EffortOption, ModelInfo
        from services.cowork_agent.storm.engine.catalog import Catalog
        labelled = (EffortOption(id="low", label="Low", description="Quick"), EffortOption(id="xhigh", label="Extra high"))
        catalog = Catalog.of(AGENT, [
            ModelInfo(id="default", name="Default", is_default=True, cli_choice=True, effort_options=labelled),
            ModelInfo(id="big", name="Big", description="For hard work", effort_options=labelled,
                      default_effort="xhigh", aliases={"big-low": "low"}),
            ModelInfo(id="quick", name="Quick", takes_effort=False)])
        with mock.patch.object(self.chats, "catalog", mock.AsyncMock(return_value=catalog)) as read:
            listed = await self.call(self.pc_token, "list_models", agent=AGENT)
        self.assertEqual(read.await_args.kwargs, {"bounded": True})
        self.assertEqual(listed, {"agent": AGENT, "default_is_last_used": False, "models": [
            {"id": "big", "name": "Big", "description": "For hard work", "is_default": False,
             "default_effort": "xhigh", "efforts": [{"id": "low", "label": "Low", "description": "Quick"},
                                                    {"id": "xhigh", "label": "Extra high", "description": None}]},
            {"id": "quick", "name": "Quick", "description": None, "is_default": False, "default_effort": None,
             "efforts": []}]})
        runtimes = await self.call(self.pc_token, "list_models")
        self.assertEqual(runtimes["runtimes"][0], {"agent": AGENT, "default": True})

    async def test_list_models_default_model_is_listed(self) -> None:
        listed = await self.call(self.pc_token, "list_models", agent=AGENT)
        self.assertNotIn("default", [m["id"] for m in listed["models"]])           # the CLI's own-choice row
        self.assertIn("haiku", [m["id"] for m in listed["models"]])
        self.assertEqual([e["id"] for e in listed["models"][0]["efforts"]], ["low", "medium", "high", "xhigh", "max"])

    async def test_list_models_unknown_runtime(self) -> None:
        said = await self.refused(self.pc_token, "list_models", agent="nope")
        self.assertEqual(said, f"nope isn't available; runtimes now: {AGENT}.")

    async def test_list_models_catalog_unreadable(self) -> None:
        from unittest import mock
        refused = ChatRefused("catalog_slow", f"{AGENT}'s models weren't read within 5 s", status=503)
        with mock.patch.object(self.chats, "catalog", mock.AsyncMock(side_effect=refused)):
            said = await self.refused(self.pc_token, "list_models", agent=AGENT)
        self.assertTrue(said.startswith(f"{AGENT}'s models weren't read within 5 s"), said)
        self.assertIn("try again", said)

    async def test_list_models_says_a_last_used_default(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from services.cowork_agent.adapters.contract import FeatureSupport
        runtime = self.kit.engine.runtime(AGENT)
        last_used = SimpleNamespace(features={"models": FeatureSupport(support="native",
                                                                       behaviour="default_is_last_used")})
        with mock.patch.object(type(runtime), "features", return_value=last_used):
            listed = await self.call(self.pc_token, "list_models", agent=AGENT)
        self.assertTrue(listed["default_is_last_used"])


class WorkspaceInProjectTests(CommsTestCase):
    """12-21: the workspace coordinator runs a project's thread tools in the
    project it names, as that project's coordinator would
    (``comms/workspace.py``): the same checks and records, both calls
    recorded, and the owner's request followed back to the workspace."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.workspace = await self.chats.workspace()
        self.ws = await self.coordinator(self.workspace)
        self.ws_token = await self.token(self.ws)

    async def _start(self, text: str = "Add dark mode to demo") -> tuple[dict, dict]:
        said = await self.owner_message(self.workspace, text)
        started = await self.call(self.ws_token, "create_task", project="demo", message_id=said["id"],
                                  title="Dark mode", instructions="Add a dark theme.", ack="Started in demo.",
                                  **CHOICE)
        return said, started

    async def test_it_starts_a_thread_in_a_project_that_serves_the_owners_request(self) -> None:
        said, started = await self._start()
        self.assertEqual(started["project"], "demo")
        # The thread is the project's, anchored on a copy of the owner's message with its true author.
        [(anchor_chat, author, text, via)] = self.rows(
            "SELECT chat_id, author_kind, text, json_extract(extra, '$.forwarded_from.via') FROM messages "
            "WHERE id = ?", (started["thread_id"],))
        self.assertEqual((anchor_chat, author, text, json.loads(via)), (self.chat["id"], "owner", said["text"],
                                                                        ["workspace"]))
        [(brief_from, instructions)] = self.rows("SELECT from_session, note FROM hops WHERE id = ?",
                                                 (started["hop_id"],))
        self.assertEqual(brief_from, self.pc)
        self.assertTrue(instructions.startswith("Briefed by the workspace coordinator"))
        # The owner's request follows the thread, so its outcome comes back to the workspace.
        self.assertEqual(self.rows("SELECT id, state, message_id FROM workspace_requests"),
                         [(started["hop_id"], "open", said["id"])])
        self.assertEqual(self.rows("SELECT chat_id, thread_ts FROM workspace_request_threads"),
                         [(self.chat["id"], started["thread_id"])])
        # The project hears it from XO; the owner gets the ack here.
        self.assertIn(("system", "The workspace coordinator started a thread here: “Dark mode”."), self.rows(
            "SELECT author_kind, text FROM messages WHERE chat_id = ? AND thread_ts IS NULL", (self.chat["id"],)))
        self.assertEqual(self.rows("SELECT text FROM messages WHERE chat_id = ? AND author_kind = 'agent'",
                                   (self.workspace["id"],)), [("Started in demo.",)])
        # Both calls are recorded: the project coordinator's, made for the workspace, and the workspace's own.
        calls = [json.loads(d) for (d,) in self.rows(
            "SELECT data FROM events WHERE type = 'comms.call' AND json_extract(data, '$.tool') = 'create_task'")]
        self.assertEqual(sorted((c["role"], c.get("acting_for"), c.get("project")) for c in calls),
                         [("project-coordinator", self.ws, None), ("workspace-coordinator", None, "demo")])

    async def test_a_retried_start_is_the_same_task_and_copies_nothing_twice(self) -> None:
        said, started = await self._start()
        again = await self.call(self.ws_token, "create_task", project="demo", message_id=said["id"],
                                title="Dark mode", instructions="Add a dark theme.", ack="Started in demo.", **CHOICE)
        self.assertEqual((again["task_id"], again.get("repeated")), (started["task_id"], True))
        self.assertEqual(self.rows("SELECT count(*) FROM messages WHERE chat_id = ? AND author_kind = 'owner'",
                                   (self.chat["id"],)), [(1,)])
        self.assertEqual(self.rows("SELECT count(*) FROM workspace_requests"), [(1,)])

    async def test_work_it_starts_itself_is_anchored_on_its_own_line(self) -> None:
        started = await self.call(self.ws_token, "create_task", project="demo", title="Tidy the README",
                                  instructions="Fix the broken links.", **CHOICE)
        [(author, text)] = self.rows("SELECT author_id, text FROM messages WHERE id = ?", (started["thread_id"],))
        self.assertEqual((author, text), ("workspace-coordinator",
                                          "The workspace coordinator started a thread here: “Tidy the README”."))
        self.assertEqual(self.rows("SELECT count(*) FROM workspace_requests"), [(0,)])

    async def test_a_thread_says_which_workspace_chat_started_it(self) -> None:
        by_workspace = {"chat_id": self.workspace["id"]}
        said, cited = await self._start()
        uncited = await self.call(self.ws_token, "create_task", project="demo", title="Tidy the README",
                                  instructions="Fix the broken links.", **CHOICE)
        asked = await self.owner_message(self.chat, "Fix the login page")
        own = await self.call(await self.token(self.pc), "create_task", message_id=asked["id"], title="Fix login",
                              instructions="The form posts to the wrong URL.", **CHOICE)
        expected = {cited["thread_id"]: by_workspace, uncited["thread_id"]: by_workspace, own["thread_id"]: None}
        # Live: the event that announces each thread has it.
        announced = [json.loads(d) for (d,) in self.rows(
            "SELECT data FROM events WHERE type = 'thread' AND json_extract(data, '$.title') IS NOT NULL")]
        self.assertEqual({t["ts"]: t["started_by"] for t in announced}, expected)
        # A thread from before it was kept on the root has it from its request; one moved elsewhere keeps it.
        await self.kit.engine.write(lambda w: w.execute(
            "UPDATE messages SET extra = json_remove(extra, '$.started_by') WHERE id = ?", (cited["thread_id"],)))
        for thread_id in (cited["thread_id"], uncited["thread_id"]):
            moved = await self.call(self.ws_token, "continue_thread", project="demo", thread_id=thread_id,
                                    agent=AGENT, reason="the owner asked", context_message_ids=[said["id"]])
            expected[moved["thread_id"]] = by_workspace
        listed = await views.list_threads(self.chats, self.chat["id"])
        self.assertEqual({t["ts"]: t["started_by"] for t in listed}, expected)

    async def test_it_steers_and_lists_a_projects_threads(self) -> None:
        said, started = await self._start()
        listed = await self.call(self.ws_token, "list_thread_sessions", project="demo")
        self.assertIn(started["thread_id"], json.dumps(listed))
        more = await self.owner_message(self.workspace, "Make the dark mode the default")
        sent = await self.call(self.ws_token, "message_thread", project="demo", thread_id=started["thread_id"],
                               context_message_ids=[more["id"]])
        self.assertEqual(sent["thread_id"], started["thread_id"])
        self.assertEqual(self.rows("SELECT count(*) FROM workspace_requests"), [(2,)])
        fetched = await self.call(self.ws_token, "fetch_thread", project="demo", thread_id=started["thread_id"])
        self.assertEqual(fetched["thread_id"], started["thread_id"])

    async def test_it_needs_a_real_project_and_cites_only_its_chat_or_that_projects(self) -> None:
        said = await self.owner_message(self.workspace, "Add dark mode")
        self.assertIn("no project 'nope'", await self.refused(
            self.ws_token, "create_task", project="nope", message_id=said["id"], title="x", instructions="x"))
        other = await self.project("other")
        elsewhere = await self.owner_message(other, "not yours to cite")
        self.assertIn("There is no message", await self.refused(
            self.ws_token, "create_task", project="demo", message_id=elsewhere["id"], title="x", instructions="x"))
        self.assertIn("is not a tool for", await self.refused(await self.token(self.pc), "share_files", paths=["a"]))

    async def test_a_founder_stop_of_the_project_coordinator_holds_the_workspaces_calls_there(self) -> None:
        from services.cowork_agent.storm.control import founder
        said = await self.owner_message(self.workspace, "Add dark mode")
        await founder.stop(self.kit.engine, "coordinator", self.chat["id"])
        refused = await self.refused(self.ws_token, "create_task", project="demo", message_id=said["id"],
                                     title="x", instructions="x", **CHOICE)
        self.assertTrue(refused.startswith("Stopped by the founder at "), refused)
        self.assertEqual(self.rows("SELECT count(*) FROM threads"), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM messages WHERE chat_id = ?", (self.chat["id"],)), [(0,)])

    async def test_the_tools_name_their_project_only_for_the_workspace(self) -> None:
        listed = {t["name"]: t for t in tools.tools_for("workspace-coordinator")}
        self.assertEqual(listed["create_task"]["inputSchema"]["required"], ["project", "title", "instructions"])
        self.assertNotIn("project_ack", listed["create_task"]["inputSchema"]["properties"])
        self.assertNotIn("project", listed["fetch_thread"]["inputSchema"]["required"])
        project = {t["name"]: t for t in tools.tools_for("project-coordinator")}
        self.assertNotIn("project", project["create_task"]["inputSchema"]["properties"])
