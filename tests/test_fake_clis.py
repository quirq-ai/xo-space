"""The fake CLIs speak their protocols (storm ch 06 §1).

Each fake is started through the real executor, as a runtime will start it,
and driven both ways: what it prints, what it records, and that a host reply
reaches it. A step that doesn't match must fail loudly, never pass silently.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from tests.fakes import MISMATCH_EXIT, expect, install, scenario, write
from tests.fakes import claude, codex
from tests.fakes.host import ScriptedHost

TIMEOUT = 10


class _FakeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.host = ScriptedHost()
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root), "XO_MARKER": "1"}

    async def start(self, fake, *args: str):
        proc = await self.host.launcher.spawn([str(fake.path), *args], cwd=str(self.root), env=self.env,
                                              label=fake.path.name)
        self.addAsyncCleanup(proc.terminate, 2.0)
        return proc, proc.lines()

    async def send(self, proc, message: dict) -> None:
        await proc.write((json.dumps(message) + "\n").encode())

    async def read(self, lines) -> dict:
        return json.loads(await asyncio.wait_for(anext(lines), TIMEOUT))


class EngineTests(_FakeTest):
    async def test_model_free_invocation_is_answered_and_recorded(self) -> None:
        fake = install("claude", self.bin, scenario([], argv=[claude.version()]))
        proc, lines = await self.start(fake, "--version")
        self.assertEqual(await asyncio.wait_for(anext(lines), TIMEOUT), claude.VERSION.encode())
        self.assertEqual(await proc.wait(), 0)
        run = fake.invocations()[0]
        self.assertEqual((run["argv"], run["cwd"], run["env"]["XO_MARKER"], run["exit"]),
                         (["--version"], str(self.root), "1", 0))

    async def test_a_step_that_does_not_match_fails_loudly(self) -> None:
        fake = install("claude", self.bin, scenario([expect({"type": "user"})]))
        proc, _ = await self.start(fake)
        await self.send(proc, {"type": "control_request", "request": {"subtype": "interrupt"}})
        self.assertEqual(await asyncio.wait_for(proc.wait(), TIMEOUT), MISMATCH_EXIT)
        self.assertIn("expected", proc.stderr_tail())
        self.assertIn("mismatch", fake.invocations()[0])

    async def test_bound_values_are_substituted_and_stdin_recorded(self) -> None:
        fake = install("codex", self.bin, scenario(codex.call("thread/start", {"thread": {"id": "th_1"}})))
        proc, lines = await self.start(fake)
        await self.send(proc, {"id": 42, "method": "thread/start", "params": {"cwd": "/w"}})
        self.assertEqual(await self.read(lines), {"id": 42, "result": {"thread": {"id": "th_1"}}})
        await proc.close_stdin()
        self.assertEqual(await asyncio.wait_for(proc.wait(), TIMEOUT), 0)
        self.assertEqual(fake.invocations()[0]["stdin"], [{"id": 42, "method": "thread/start", "params": {"cwd": "/w"}}])

    async def test_a_write_step_writes_in_the_working_folder(self) -> None:
        fake = install("claude", self.bin, scenario([write(".claude/settings.json", '{"hooks": {}}'), {"exit": 0}]))
        proc, _ = await self.start(fake)
        self.assertEqual(await asyncio.wait_for(proc.wait(), TIMEOUT), 0)
        self.assertEqual((self.root / ".claude" / "settings.json").read_text(encoding="utf-8"), '{"hooks": {}}')


    async def test_runs_that_overlap_never_interleave(self) -> None:
        """Every record line names its process: a line written by the first
        run after the second started is still filed under the first."""
        fake = install("codex", self.bin, scenario([*codex.call("one", {"n": 1}), *codex.call("two", {"n": 2})]))
        first, first_lines = await self.start(fake, "first")
        await self.send(first, {"id": 1, "method": "one"})
        await self.read(first_lines)                       # its argv is recorded before it answers
        second, second_lines = await self.start(fake, "second")
        await self.send(second, {"id": 1, "method": "one"})
        await self.read(second_lines)
        await self.send(first, {"id": 2, "method": "two"})
        await self.read(first_lines)
        await self.send(second, {"id": 2, "method": "two"})
        await self.read(second_lines)
        for proc in (first, second):
            await proc.close_stdin()
            self.assertEqual(await asyncio.wait_for(proc.wait(), TIMEOUT), 0)
        runs = fake.invocations()
        self.assertEqual([run["argv"] for run in runs], [["first"], ["second"]])      # start order
        for run in runs:
            self.assertEqual([line["method"] for line in run["stdin"]], ["one", "two"])
            self.assertEqual(run["exit"], 0)
            self.assertNotIn("pid", run)                                            # the API is unchanged


    def test_a_line_still_being_written_is_not_read(self) -> None:
        """A test reads the record while fakes still write to it."""
        fake = install("claude", self.bin, scenario([]))
        whole = json.dumps({"pid": 1, "argv": ["claude", "-p"], "cwd": "/w", "env": {}})
        fake.record.write_text(whole + "\n" + whole[:20], encoding="utf-8")
        self.assertEqual([run["argv"] for run in fake.invocations()], [["claude", "-p"]])


if __name__ == "__main__":
    unittest.main()
