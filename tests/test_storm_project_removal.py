"""Removing a project through XO while its threads work, on the fake claude
CLI and a real temp git project: its work is stopped before the erase, its
chat is retired after it, and a removal that doesn't happen lets it go on."""

from __future__ import annotations

import shutil
import unittest
from unittest import mock

from services import project_management
from services.cowork_agent.storm.control import founder
from services.errors import ServiceError
from tests.storm_engine_kit import message
from tests.test_storm_thread_delete import CHAT, TS, Case, running_turn


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class ProjectRemovalTests(Case):
    async def remove(self) -> dict:
        return await project_management.remove_project("demo", "demo")

    def retired(self) -> bool:
        return self.kit.rows("SELECT retired_at FROM chats WHERE id = ?", (CHAT,)) != [(None,)]

    async def test_a_working_thread_is_stopped_before_its_tree_is_erased(self) -> None:
        await self.boot(running_turn())
        sid = await self.thread()
        await self.engine.deliver(sid, message(1))
        await self.kit.recorder.seen("step.tool", session_id=sid)
        self.assertTrue((self.tree() / "wip.txt").exists())            # uncommitted: the person's yes covers it
        erase, seen = project_management._recheck_and_erase, []

        def erasing(*args):
            seen.append((self.engine.active([sid]), len(self.kit.recorder.of("session.halted", sid)), self.retired()))
            erase(*args)
        with mock.patch.object(project_management, "_recheck_and_erase", erasing):
            self.assertTrue((await self.remove())["removed"])
        self.assertEqual(seen, [([], 1, False)])
        self.assertFalse(self.project.exists())
        self.assertTrue(self.retired())
        self.assertEqual(await founder.live(self.engine), [])          # no pause outlives the removal
        listed = await self.trees.listing()
        self.assertEqual(listed["worktrees"], [])
        self.assertEqual([(r["thread_ts"], r["removed_by"]) for r in listed["removed"]], [(TS, "project")])

    async def test_a_refusal_after_the_stop_lifts_the_pause_and_keeps_the_queue(self) -> None:
        await self.boot()
        sid = await self.thread()
        await self.engine.deliver(sid, message(1))

        def refuse(*_args):
            raise ServiceError("project_changed", "changed", 409)
        with mock.patch.object(project_management, "_recheck_and_erase", refuse), self.assertRaises(ServiceError):
            await self.remove()
        self.assertTrue(self.tree().exists())
        self.assertFalse(self.retired())
        self.assertEqual(await founder.live(self.engine), [])
        self.assertEqual(self.kit.rows("SELECT state FROM wakes WHERE session_id = ?", (sid,)), [("queued",)])

    async def test_a_founders_own_hold_outlives_a_refused_removal(self) -> None:
        await self.boot()
        await self.thread()
        await founder.stop(self.engine, "chat", CHAT)
        with mock.patch.object(project_management, "_recheck_and_erase", side_effect=ServiceError("x", "x", 409)), \
                self.assertRaises(ServiceError):
            await self.remove()
        self.assertEqual([(i.scope_id, i.value) for i in await founder.live(self.engine)], [(CHAT, "stopped")])

    async def test_a_process_that_survives_the_stop_keeps_the_project(self) -> None:
        await self.boot()
        await self.thread()
        pause = founder.pause

        async def survived(*args):
            acted = await pause(*args)
            return mock.Mock(swept=mock.Mock(survived=("a process",)), halted=acted.halted)
        with mock.patch.object(founder, "pause", survived), self.assertRaises(ServiceError) as caught:
            await self.remove()
        self.assertEqual((caught.exception.code, caught.exception.status), ("session_busy", 409))
        self.assertTrue(self.tree().exists())
        self.assertFalse(self.retired())
        self.assertEqual(await founder.live(self.engine), [])


if __name__ == "__main__":
    unittest.main()
