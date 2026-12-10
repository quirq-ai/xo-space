"""Continuing a thread's work in a new linked thread (mixed-runtime plan,
step 9): ``chats/continuation.py`` and the coordinator's tool."""

from __future__ import annotations

import json
import subprocess
from unittest import mock

from services.cowork_agent.storm.chats import continuation
from services.cowork_agent.storm.comms import calls
from services.cowork_agent.storm.worktrees import trees
from tests.storm_comms_kit import CHOICE, CommsTestCase
from tests.storm_engine_kit import AGENT


def sh(cwd, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class ContinueTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        self.root = await self.owner_message(self.chat, "Fix the login page")
        started = await self.call(self.pc_token, "create_task", message_id=self.root["id"],
                                  title="Fix login", instructions="The form posts to the wrong URL.", **CHOICE)
        self.old_session = started["session_id"]
        self.asked = await self.owner_message(self.chat, "Move the login work to the other runtime")

    async def test_a_coordinator_moves_a_thread_the_owner_asked_to_move(self) -> None:
        moved = await self.call(self.pc_token, "continue_thread", thread_id=self.root["id"], agent=AGENT,
                                reason="the owner asked", context_message_ids=[self.asked["id"]])
        new_ts = moved["thread_id"]
        self.assertEqual((moved["from_thread_id"], moved["agent"], moved["wip"]), (self.root["id"], AGENT, None))
        # The new thread: on a timeline message that says where it came from, its own session.
        (text, extra), = self.rows("SELECT text, extra FROM messages WHERE id = ?", (new_ts,))
        self.assertTrue(text.startswith("Continuing “Fix login” on"))
        self.assertEqual(json.loads(extra)["continued_from"], self.root["id"])
        self.assertEqual(self.rows("SELECT title, session_id FROM threads WHERE ts = ?", (new_ts,)),
                         [("Fix login (continued)", moved["session_id"])])
        # Its first input is XO's handoff, ending with the checkpoint.
        (envelope,) = [w[2] for w in self.wakes(moved["session_id"]) if w[0] == f"continue:{self.root['id']}"]
        self.assertIn(f'<continuation from-thread="{self.root["id"]}"', envelope)
        self.assertIn("Fix the login page", envelope)                     # the original request, word for word
        self.assertIn("The form posts to the wrong URL.", envelope)        # the brief
        self.assertIn("checkpoint", envelope)
        # The old thread: frozen, linked, and it says so.
        self.assertEqual(self.thread_rows(ts=self.root["id"]), [("paused",)])
        self.assertIsNotNone(self.rows("SELECT paused FROM sessions WHERE id = ?", (self.old_session,))[0][0])
        self.assertEqual(await self.kit.engine.store.read(
            lambda conn: continuation.continued_to(conn, self.chat["id"], self.root["id"])), new_ts)
        notes = [t for (t,) in self.rows("SELECT text FROM messages WHERE thread_ts = ? AND author_kind = 'system'",
                                         (self.root["id"],))]
        self.assertTrue(any(n.startswith("Continued in [Fix login (continued)]") for n in notes))
        # The thread rows carry the links both ways, so a cold load tells a move from a loop-breaker pause.
        from services.cowork_agent.storm.chats import views
        old_row = await views.get_thread(self.chats, self.chat["id"], self.root["id"])
        new_row = await views.get_thread(self.chats, self.chat["id"], new_ts)
        self.assertEqual((old_row["continued_in"], old_row["continued_from"]), (new_ts, None))
        self.assertEqual((new_row["continued_in"], new_row["continued_from"]), (None, self.root["id"]))
        # Once only.
        self.assertIn("continued in thread", await self.refused(
            self.pc_token, "continue_thread", thread_id=self.root["id"], reason="again",
            context_message_ids=[self.asked["id"]]))

    async def test_on_its_own_a_coordinator_moves_only_a_thread_whose_runtime_cant_take_work(self) -> None:
        self.assertIn("only when the owner asks", await self.refused(
            self.pc_token, "continue_thread", thread_id=self.root["id"], reason="I think it's better"))
        self.assertEqual(self.thread_rows(ts=self.root["id"]), [("working",)])

    async def test_a_move_that_fails_after_the_stop_leaves_the_old_thread_frozen(self) -> None:
        """Only the owner's own message there, or resuming it, lifts the
        pause (w2-w3 design §6): never a failure, whatever failed."""
        with mock.patch.object(continuation, "_snapshot", side_effect=RuntimeError("git broke")):
            self.assertEqual(await self.refused(
                self.pc_token, "continue_thread", thread_id=self.root["id"], agent=AGENT, reason="the owner asked",
                context_message_ids=[self.asked["id"]]), calls.UNEXPECTED.format(error="RuntimeError"))
        self.assertIsNotNone(self.rows("SELECT paused FROM sessions WHERE id = ?", (self.old_session,))[0][0])
        await self.kit.recorder.wait(lambda: self.thread_rows(ts=self.root["id"]) == [("paused",)])
        (said,) = self.rows("SELECT text FROM messages WHERE thread_ts = ? AND author_kind = 'system' "
                            "AND text LIKE 'Continuing this thread elsewhere failed%'", (self.root["id"],))[0]
        self.assertEqual(said, "Continuing this thread elsewhere failed (RuntimeError). It stays frozen; write here "
                               "to pick it back up with its own memory.")
        self.assertNotIn("resumed", [e.data.get("reason") for e in self.kit.recorder.of("session", self.old_session)])

    async def test_a_threads_model_and_effort_change_in_place(self) -> None:
        changed = await self.call(self.pc_token, "change_thread_setup", thread_id=self.root["id"], effort="high")
        self.assertEqual((changed["effort"], changed["applies"]), ("high", "now"))
        self.assertEqual(self.rows("SELECT json_extract(spec, '$.effort') FROM sessions WHERE id = ?",
                                   (self.old_session,)), [("high",)])
        self.assertEqual(self.rows("SELECT session_id FROM threads WHERE ts = ?", (self.root["id"],)),
                         [(self.old_session,)])                         # the same thread, the same session
        self.assertIn(("The project coordinator set effort to high.",), self.rows(
            "SELECT text FROM messages WHERE thread_ts = ? AND author_kind = 'system'", (self.root["id"],)))
        self.assertIn("isn't one of", await self.refused(self.pc_token, "change_thread_setup",
                                                         thread_id=self.root["id"], model="nope"))
        self.assertIn("model, effort or both", await self.refused(self.pc_token, "change_thread_setup",
                                                                  thread_id=self.root["id"]))

    async def test_a_model_change_that_resets_the_effort_says_so_on_the_thread(self) -> None:
        from services.cowork_agent.adapters import contract as c
        models = [c.ModelInfo(id="haiku", effort_options=c.EffortOption.plain("low")),
                  c.ModelInfo(id="big", effort_options=c.EffortOption.plain("high"), default_effort="high")]
        with mock.patch.object(type(self.kit.engine._runtimes(AGENT)), "models", mock.AsyncMock(return_value=models)):
            changed = await self.call(self.pc_token, "change_thread_setup", thread_id=self.root["id"], model="big")
        self.assertEqual((changed["model"], changed["effort"]), ("big", "high"))
        notes = [t for (t,) in self.rows("SELECT text FROM messages WHERE thread_ts = ? AND author_kind = 'system'",
                                         (self.root["id"],))]
        self.assertIn("big doesn't take effort low, so it runs at effort high, its default.", notes)

    async def test_continuation_keeps_thread_override(self) -> None:
        response = await self.http.patch(f"/api/chat/chats/{self.chat['id']}/threads/{self.root['id']}",
                                         json={"permission_mode": "auto_xo"})
        self.assertEqual(response.status_code, 200, response.text)
        moved = await self.call(self.pc_token, "continue_thread", thread_id=self.root["id"], agent=AGENT,
                                reason="the owner asked", context_message_ids=[self.asked["id"]])
        thread = (await self.http.get(f"/api/chat/chats/{self.chat['id']}/threads/{moved['thread_id']}")).json()
        self.assertEqual(thread["permission_mode"], "auto_xo")
        self.assertEqual(self.rows("SELECT json_extract(spec, '$.permissions.mode') FROM sessions WHERE id = ?",
                                   (moved["session_id"],)), [("auto_reviewed",)])

    async def test_a_runtime_the_project_doesnt_allow_is_refused_before_anything_changes(self) -> None:
        self.assertIn("has no storm runtime", await self.refused(
            self.pc_token, "continue_thread", thread_id=self.root["id"], agent="nope", reason="x",
            context_message_ids=[self.asked["id"]]))
        self.assertEqual(self.rows("SELECT paused FROM sessions WHERE id = ?", (self.old_session,)), [(None,)])


class SnapshotTests(CommsTestCase):
    async def test_the_old_worktree_is_committed_and_the_new_thread_branches_from_it(self) -> None:
        await self.boot()
        project = self.kit.projects / "repo"
        project.mkdir()
        sh(project, "init", "-q", "-b", "main")
        (project / "app.py").write_text("print('v1')\n")
        sh(project, "add", "-A")
        sh(project, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        base = sh(project, "rev-parse", "HEAD")
        chat = await self.project("repo")
        old_tree = await trees.ensure(project, "cmsg_old", chat_id=chat["id"])
        (old_tree.path / "app.py").write_text("print('v2, half done')\n")
        (old_tree.path / "new.py").write_text("x = 1\n")                 # untracked: kept too
        old = {"ts": "cmsg_old", "worktree_path": str(old_tree.path), "base_commit": base}
        wip = await continuation._snapshot(self.chats, chat, old, "cmsg_new")
        self.assertEqual(sh(old_tree.path, "rev-parse", "HEAD"), wip["sha"])
        self.assertIn("WIP: thread cmsg_old continued in thread cmsg_new", sh(old_tree.path, "log", "-1", "--format=%s"))
        new_path = trees.tree_path(project, "cmsg_new")
        self.assertEqual(sh(new_path, "rev-parse", "HEAD"), wip["sha"])
        self.assertEqual(sh(new_path, "rev-parse", "--abbrev-ref", "HEAD"), wip["branch"])
        self.assertEqual((new_path / "new.py").read_text(), "x = 1\n")
        self.assertEqual(wip["base"], base)
        self.assertIn("app.py", wip["stat"])
        self.assertIn("new.py", wip["stat"])
