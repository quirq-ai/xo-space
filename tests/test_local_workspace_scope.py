"""Local root changes fence historical work before a runtime can open.

All state is temporary. The fake runtime records admission and immediately
refuses to open; no CLI, model, or live server is used.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import engine as engine_module
from services.cowork_agent.storm.chats import rows
from services.cowork_agent.storm.engine import Wake, records
from services.cowork_agent.storm.local_scope import HOLD_REASON, LocalWorkspaceScope
from tests.test_storm_workspace_root import Runtime


class LocalWorkspaceScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.current = self.root / "current-projects"
        self.old = self.root / "old-projects"
        self.home = self.root / "home"
        for folder in (self.current, self.old, self.home):
            folder.mkdir()
        self.env = patch.dict(os.environ, {
            "QUIRQ_STATE_ROOT": str(self.root / "state"),
            "XO_PROJECTS_ROOT": str(self.current),
            "AI_WORKSPACE_ROOT": str(self.current),
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PORT": "50198",
        })
        self.env.start()
        self.scope = LocalWorkspaceScope()
        self.runtime = Runtime()
        self.runtime.open = AsyncMock(side_effect=c.RuntimeFailure(
            "unsupported", "Test captured a permitted open; no model was started.", retryable=False))
        self.following = type("FollowingPreparer", (), {"prepare": AsyncMock()})()
        self.engine = await engine_module.boot(
            runtimes=lambda _name: self.runtime, providers=[self.runtime.name],
            preparers=[self.scope, self.following])
        self.assertIsNotNone(self.engine)
        # Exercise _attach deliberately, without racing background admission
        # against the fixture's writes. Store, preparers and pausing remain real.
        admissions = [task for task in self.engine.background_loops()
                      if task.get_name() == "storm-admission"]
        for task in admissions:
            task.cancel()
        await asyncio.gather(*admissions, return_exceptions=True)

    async def asyncTearDown(self):
        await engine_module.shutdown()
        self.env.stop()
        self.temp.cleanup()

    async def session(self, cwd, *, role="plain", project=None, thread_ts=None, add_dirs=()):
        chat_id = None
        if project is not None:
            chat, _ = await self.engine.write(lambda w: rows.project_chat(w, name=project, pid=None))
            chat_id = chat["id"]
        return await self.engine.create_session(
            c.SessionSpec(cwd=str(cwd), add_dirs=tuple(map(str, add_dirs))),
            agent=self.runtime.name, role=role, preset="scope-test", chat_id=chat_id,
            thread_ts=thread_ts)

    async def seed_history_and_wake(self, sid):
        def seed(w):
            records.ensure_turn(w, records.Ids(sid), "historic-turn", "person", 0)
            w.execute("UPDATE turns SET status='finished' WHERE id='historic-turn'")
            w.append("step.text", {"text": "Keep my historical answer."},
                     session_id=sid, turn_id="historic-turn", epoch=0)
            w.wake(sid, Wake(id="msg:pending", text="Keep my queued request.", origin="person"))
        await self.engine.write(seed)

    async def retained(self, sid):
        return await self.engine.store.read(lambda conn: {
            "history": conn.execute("SELECT json_extract(data, '$.text') FROM events "
                                    "WHERE session_id=? AND type='step.text'", (sid,)).fetchall(),
            "turns": conn.execute("SELECT id,status FROM turns WHERE session_id=?", (sid,)).fetchall(),
            "wakes": conn.execute("SELECT id,state,envelope,done_at FROM wakes WHERE session_id=?",
                                  (sid,)).fetchall(),
        })

    def test_plain_scope_requires_an_existing_folder_inside_current_root(self):
        for cwd, add_dirs in ((self.old, ()), (self.current / "missing", ()),
                              (self.current, (self.old,))):
            with self.subTest(cwd=cwd, add_dirs=add_dirs):
                self.assertTrue(self.scope.outside(
                    c.SessionSpec(cwd=str(cwd), add_dirs=tuple(map(str, add_dirs))),
                    role="plain", kind=None, project=None))
        self.assertFalse(self.scope.outside(c.SessionSpec(cwd=str(self.current)),
                                           role="plain", kind=None, project=None))

    async def test_old_plain_session_is_paused_before_open_and_keeps_history_and_wakes(self):
        sid = await self.session(self.old)
        await self.seed_history_and_wake(sid)
        before = await self.retained(sid)
        self.assertIsNone(await self.engine._attach(sid))
        self.runtime.open.assert_not_awaited()
        self.following.prepare.assert_not_awaited()
        self.assertEqual((await self.engine.get_session(sid))["paused"], HOLD_REASON)
        self.assertEqual(await self.retained(sid), before)
        self.assertEqual(before["wakes"], [("msg:pending", "queued", "Keep my queued request.", None)])

    async def test_missing_project_is_refused_even_when_its_stored_cwd_is_inside_current_root(self):
        sid = await self.session(self.current, role="project-coordinator", project="deleted-project")
        self.assertIsNone(await self.engine._attach(sid))
        self.runtime.open.assert_not_awaited()
        self.following.prepare.assert_not_awaited()
        self.assertEqual((await self.engine.get_session(sid))["paused"], HOLD_REASON)
        self.assertFalse((self.current / "deleted-project").exists())

    async def test_workspace_in_current_root_reaches_runtime_without_being_paused(self):
        sid = await self.session(self.current, role="workspace-coordinator")
        self.assertIsNone(await self.engine._attach(sid))  # our fake open deliberately stops here
        self.runtime.open.assert_awaited_once()
        self.following.prepare.assert_awaited_once()
        self.assertEqual(self.runtime.open.await_args.args[0].cwd, str(self.current))
        self.assertIsNone((await self.engine.get_session(sid))["paused"])

    async def test_new_canonical_thread_worktree_is_allowed_before_its_folder_exists(self):
        project = self.current / "new-project"
        project.mkdir()
        thread_ts = "cmsg_0123456789abcdef"
        worktree = project / ".xo" / "worktrees" / f"thread-{thread_ts}"
        sid = await self.session(worktree, role="thread", project=project.name, thread_ts=thread_ts)
        self.assertFalse(worktree.exists())
        self.assertIsNone(await self.engine._attach(sid))
        self.runtime.open.assert_awaited_once()
        self.following.prepare.assert_awaited_once()
        self.assertEqual(self.runtime.open.await_args.args[0].cwd, str(worktree))
        self.assertIsNone((await self.engine.get_session(sid))["paused"])
        self.assertFalse(worktree.exists(), "the scope guard does not create a checkout itself")

    def test_project_scope_does_not_accept_another_project_or_unrelated_nested_folder(self):
        project = self.current / "active-project"
        other = self.current / "another-project"
        project.mkdir()
        other.mkdir()
        thread_ts = "cmsg_0123456789abcdef"
        for role, cwd, ts in (
            ("project-coordinator", other, None),
            ("project-coordinator", project / "nested-old-workspace", None),
            ("thread", project / "arbitrary-missing", thread_ts),
            ("thread", project / ".xo" / "worktrees" / "thread-other", thread_ts),
            ("thread", other / ".xo" / "worktrees" / f"thread-{thread_ts}", thread_ts),
        ):
            with self.subTest(role=role, cwd=cwd):
                self.assertTrue(self.scope.outside(c.SessionSpec(cwd=str(cwd)), role=role,
                                                  kind="project", project=project.name, thread_ts=ts))

    async def test_boot_scan_holds_only_stale_sessions_and_preserves_existing_holds(self):
        stale = await self.session(self.old)
        current = await self.session(self.current)
        workspace = await self.session(self.old, role="workspace-coordinator")
        already_paused = await self.session(self.old)
        retired = await self.session(self.old)
        await self.engine.pause(already_paused, reason="Paused by the owner.")
        await self.engine.write(lambda w: w.execute(
            "UPDATE sessions SET retired_at=? WHERE id=?", (w.now, retired)))
        await self.seed_history_and_wake(stale)
        before = await self.retained(stale)
        await self.scope.hold_existing(self.engine)
        pauses = await self.engine.store.read(lambda conn: dict(conn.execute("SELECT id,paused FROM sessions")))
        self.assertEqual(pauses, {stale: HOLD_REASON, current: None, workspace: None,
                                  already_paused: "Paused by the owner.", retired: None})
        self.assertEqual(await self.retained(stale), before)
        self.runtime.open.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
