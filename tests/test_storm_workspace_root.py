"""Changing the projects root must never reuse a coordinator's old scope."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm import engine as engine_module
from services.cowork_agent.storm.chats import ChatRefused, Chats, live_coordinator, rows


class Runtime:
    name = "test_runtime"
    contract_version = c.CONTRACT_VERSION

    def __init__(self):
        self.open = AsyncMock(side_effect=AssertionError("An idle replacement must not run a model"))

    def check(self, spec):
        return c.SupportReport(items=tuple(c.SupportItem(feature=name, support="native", mechanism="test",
                                                         enforced_by="host") for name in
                          ("orchestration", "tools.deny", "permissions.mode", "mcp_servers")))

    def features(self):
        return c.FeatureList(agent=self.name, cli_version="test", contract_version=c.CONTRACT_VERSION,
                             features={"permissions.mode": c.FeatureSupport(support="native",
                                                                            values=("deny_unasked",))})

    async def describe(self):
        return c.RuntimeInfo(cli_path=None, cli_version="test", logged_in=True)


class WorkspaceRootTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.old, self.new = root / "old-projects", root / "empty-projects"
        self.old.mkdir()
        self.new.mkdir()
        self.env = patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(root / "state"),
                                          "XO_PROJECTS_ROOT": str(self.old), "PORT": "50199"})
        self.env.start()
        self.runtime = Runtime()
        self.engine = await engine_module.boot(runtimes=lambda _name: self.runtime, providers=[self.runtime.name])
        self.chats = Chats(self.engine, None)
        self.chats.runtime_for = AsyncMock(return_value=(self.runtime.name, self.runtime))
        self.workspace = await self.chats.workspace()
        self.original = await self.chats.with_coordinator(self.workspace, lambda _w, sid: sid)

    async def asyncTearDown(self):
        await self.chats.stop()
        await engine_module.shutdown()
        self.env.stop()
        self.temp.cleanup()

    async def test_root_change_keeps_history_and_starts_an_idle_successor_in_new_folder(self):
        message = await self.engine.write(lambda w: rows.add_message(
            w, chat_id=self.workspace["id"], author_kind="owner", author_id="owner", text="Keep my history."))
        os.environ["XO_PROJECTS_ROOT"] = str(self.new)
        self.assertEqual(await self.chats.recycle_if_due(self.workspace), "upgrade")
        successor = await self.engine.store.read(lambda conn: live_coordinator(conn, self.workspace["id"]))
        self.assertNotEqual(successor, self.original)
        old = await self.engine.get_session(self.original)
        new = await self.engine.get_session(successor)
        self.assertEqual(old["cwd"], str(self.old))
        self.assertEqual(new["cwd"], str(self.new))
        self.assertEqual(new["state"], "cold")
        facts = await self.engine.store.read(lambda conn: {
            "predecessor": conn.execute("SELECT predecessor FROM sessions WHERE id=?", (successor,)).fetchone()[0],
            "old_retired": conn.execute("SELECT retired_at IS NOT NULL FROM sessions WHERE id=?",
                                        (self.original,)).fetchone()[0],
            "message": conn.execute("SELECT text FROM messages WHERE id=?", (message["id"],)).fetchone()[0],
            "wakes": conn.execute("SELECT count(*) FROM wakes WHERE session_id=?", (successor,)).fetchone()[0],
        })
        self.assertEqual(facts, {"predecessor": self.original, "old_retired": 1,
                                 "message": "Keep my history.", "wakes": 0})
        self.assertEqual(list(self.new.iterdir()), [])
        self.runtime.open.assert_not_awaited()

    async def test_same_resolved_folder_does_not_replace_coordinator(self):
        os.environ["XO_PROJECTS_ROOT"] = str(self.old / ".." / self.old.name)
        self.assertIsNone(await self.chats.recycle_if_due(self.workspace))
        current = await self.engine.store.read(lambda conn: live_coordinator(conn, self.workspace["id"]))
        self.assertEqual(current, self.original)
        self.runtime.open.assert_not_awaited()

    async def test_busy_coordinator_is_not_replaced_mid_input(self):
        os.environ["XO_PROJECTS_ROOT"] = str(self.new)
        await self.engine.write(lambda w: w.execute("UPDATE sessions SET status='running' WHERE id=?",
                                                  (self.original,)))
        self.assertIsNone(await self.chats.recycle_if_due(self.workspace))
        current = await self.engine.store.read(lambda conn: live_coordinator(conn, self.workspace["id"]))
        self.assertEqual(current, self.original)

    async def test_old_project_is_not_recreated_in_new_empty_root(self):
        (self.old / "prior").mkdir()
        project = await self.chats.project("prior")
        coordinator = await self.chats.with_coordinator(project, lambda _w, sid: sid)
        message = await self.engine.write(lambda w: rows.add_message(
            w, chat_id=project["id"], author_kind="owner", author_id="owner", text="Preserve this project."))
        os.environ["XO_PROJECTS_ROOT"] = str(self.new)
        self.assertIsNone(await self.chats.recycle_if_due(project))
        with self.assertRaises(ChatRefused) as refused:
            await self.chats.with_coordinator(project, lambda _w, sid: sid)
        self.assertEqual(refused.exception.code, "no_such_project")
        facts = await self.engine.store.read(lambda conn: {
            "live": live_coordinator(conn, project["id"]),
            "sessions": conn.execute("SELECT count(*) FROM sessions WHERE chat_id=?", (project["id"],)).fetchone()[0],
            "message": conn.execute("SELECT text FROM messages WHERE id=?", (message["id"],)).fetchone()[0],
        })
        self.assertEqual(facts, {"live": coordinator, "sessions": 1, "message": "Preserve this project."})
        self.assertEqual(list(self.new.iterdir()), [])
        self.runtime.open.assert_not_awaited()

    async def test_missing_project_cannot_start_its_first_coordinator(self):
        folder = self.old / "removed"
        folder.mkdir()
        project = await self.chats.project("removed")
        folder.rmdir()
        with self.assertRaises(ChatRefused):
            await self.chats.with_coordinator(project, lambda _w, sid: sid)
        count = await self.engine.store.read(lambda conn: conn.execute(
            "SELECT count(*) FROM sessions WHERE chat_id=?", (project["id"],)).fetchone()[0])
        self.assertEqual(count, 0)
        self.assertFalse(folder.exists())
        self.runtime.open.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
