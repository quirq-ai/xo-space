import asyncio
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.grok_build import grants, lifecycle
from services.cowork_agent.adapters.grok_build.lifecycle import sign_out
from services.cowork_agent.adapters.grok_build.runtime import runtime
from services.cowork_agent.acp.runtime import AcpRuntime
from services.cowork_agent.storm import engine as storm
from services.cowork_agent.storm.comms.tools import ROLE_TOOLS, server_for
from tests.fakes import acp_native, install
from tests.storm_engine_kit import message
from tests.storm_review_kit import ReviewTestCase
from utils.commands import run


class GrantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.toml"
        self.host = AsyncMock()
        self.host.answer_question.return_value = {"grants": grants.YES}

    def test_exact_release_catalog(self):
        self.assertCountEqual(grants.RULES, [f"MCPTool(xo_comms__{name})" for name in ROLE_TOOLS["thread"]])
        self.assertFalse(any("*" in r for r in grants.RULES))

    async def test_concurrent_opens_then_remove_only_owned_entries(self):
        for original in (b"", b"foo = 1", b"[permission] # user\r\ndeny = ['Bash(foo)']\r\n",
                         b'[permission]\nallow = [ # manual\n "MCPTool(xo_comms__reply)", "Read",\n]\n',
                         b'[other]\nallow = ["test"]\n[permission]\nallow = ["mcp__xo_comms__reply"]'):
            with self.subTest(original=original):
                self.path.write_bytes(original)
                self.host.reset_mock()
                await asyncio.gather(*(grants.ensure(self.path, self.host) for _ in range(3)))
                self.host.answer_question.assert_awaited_once()
                data = self.path.read_bytes()
                self.assertIn(grants.MARK.encode(), data)
                allowed = tomllib.loads(data.decode())["permission"]["allow"]
                self.assertEqual(sum("xo_comms__" in x for x in allowed), 30)
                self.path.write_bytes(data + b"\n[other_app]\nactive=true\n")
                with grants.removing_on_success(self.path):
                    pass
                self.assertEqual(self.path.read_bytes(), original + b"\n[other_app]\nactive=true\n")

    async def test_no_unanswered_and_already_present_never_write(self):
        for answer in (None, {}, {"grants": "No"}, {"grants": "yes"}):
            self.host.answer_question.return_value = answer
            await grants.ensure(self.path, self.host)
            self.assertFalse(self.path.exists())
        self.host.reset_mock()
        original = "[permission]\nallow=" + repr(grants.RULES)
        self.path.write_text(original)
        await grants.ensure(self.path, self.host)
        with grants.removing_on_success(self.path):
            pass
        self.host.answer_question.assert_not_called()
        self.assertEqual(self.path.read_text(), original)

    async def test_conflicts_and_malformed_settings_are_untouched(self):
        for body in ("allow=[", "allow='bad'", 'ask=["MCPTool(xo_comms__*)"]',
                     'deny=["mcp__xo_comms__reply"]', 'rules=[{tool="mcp",action="deny"}]'):
            original = "[permission]\n" + body
            self.path.write_text(original)
            with self.assertRaises(c.RuntimeFailure):
                await grants.ensure(self.path, self.host)
            self.assertEqual(self.path.read_text(), original)
        self.host.answer_question.assert_not_called()

    async def test_changed_during_consent(self):
        def edit(_):
            self.path.write_text("other = 1")
            return {"grants": grants.YES}
        self.host.answer_question.side_effect = edit
        with self.assertRaises(c.RuntimeFailure):
            await grants.ensure(self.path, self.host)
        self.assertEqual(self.path.read_text(), "other = 1")

    async def test_changed_block_is_never_removed(self):
        await grants.ensure(self.path, self.host)
        edited = self.path.read_text().replace("xo_comms__ask", "other__ask")
        self.path.write_text(edited)
        with self.assertRaises(ValueError), grants.removing_on_success(self.path):
            self.fail("Conflicts must stop sign-out before logout")
        self.assertEqual(self.path.read_text(), edited)

    async def test_sign_out_only_after_success(self):
        original = '[permission]\nallow=["MCPTool(xo_comms__reply)"]'
        self.path.write_text(original)
        await grants.ensure(self.path, self.host)
        before = self.path.read_text()
        with patch.dict(os.environ, GROK_HOME=str(self.path.parent)), patch.object(sign_out, "run_sync") as run:
            run.return_value.ok = False
            with self.assertRaises(SystemExit):
                sign_out.main("grok")
            self.assertEqual(self.path.read_text(), before)
            run.return_value.ok = True
            sign_out.main("grok")
            self.assertEqual(self.path.read_text(), original)

    async def test_lifecycle_command_runs_helper_and_preserves_new_manual_entries(self):
        await grants.ensure(self.path, self.host)
        text = self.path.read_text()
        self.path.write_text(text.removesuffix(']\n') + '"Read"]\n')
        cli = self.path.parent / "fake-grok"
        cli.write_text('#!/bin/sh\ntest "$1" = logout\n')
        cli.chmod(0o700)
        argv = [str(cli) if part == "{binary}" else part for part in lifecycle.SPEC.command("sign_out")["command"]]
        result = await run(argv, env={**os.environ, "GROK_HOME": str(self.path.parent)}, timeout=10)
        self.assertTrue(result.ok, result.output)
        self.assertEqual(tomllib.loads(self.path.read_text())["permission"]["allow"], ["Read"])

    async def test_other_sessions_skip_consent(self):
        with patch.object(AcpRuntime, "open", new_callable=AsyncMock), patch.object(grants, "ensure") as ensure:
            for mode, role in (("bypass", "thread"), ("auto", "project-coordinator"), ("auto", "plain")):
                spec = c.SessionSpec(cwd="/work", permissions=c.PermissionPolicy(mode=mode),
                                     mcp_servers=(server_for(role),))
                await runtime().open(spec, self.host, session_id="test")
            ensure.assert_not_called()


class OwnerConsentTests(ReviewTestCase):
    async def test_owner_decides_before_acp_launch(self):
        kit = self.kit
        fake = install("grok_build", kit.root / "bin", acp_native.cases()["own_mode"]())
        home = kit.home / ".grok"
        with patch.dict(os.environ, GROK_CLI_PATH=str(fake.path), GROK_HOME=str(home)):
            engine = await storm.boot(providers=("grok_build",), desk=self.queue, listeners=[kit.recorder])
            kit.engine = engine
            await self.queue.start(engine)
            spec = c.SessionSpec(cwd=str(kit.work), permissions=c.PermissionPolicy(mode="auto"),
                                 mcp_servers=(server_for("thread"),))
            sid = await engine.create_session(spec, agent="grok_build", role="plain", preset="plain_chat")
            await engine.deliver(sid, message(1, "probe"))
            item = await asyncio.wait_for(self.item("question"), 10)
            self.assertFalse((home / "config.toml").exists())
            response = await self.decide(item["id"], decision="answer", option=grants.YES)
            self.assertEqual(response.json()["delivery"], "in_call")
            await asyncio.wait_for(kit.recorder.seen("turn.finished", session_id=sid), 15)
            self.assertEqual(tomllib.loads((home / "config.toml").read_text())["permission"]["allow"], grants.RULES)
