import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.storm import engine as storm
from tests.fakes import acp_native, install
from tests.storm_engine_kit import Kit, message


class PermissionModeTests(unittest.TestCase):
    def test_grok_meta_per_mode(self):
        runtime = storm.load_runtime("grok_build")
        for mode, auto, yolo, enforced_by in (("auto", True, False, "cli"), ("bypass", False, True, "cli"),
                                              ("ask", False, False, "hook")):
            with self.subTest(mode):
                spec = c.SessionSpec(cwd="/work", permissions=c.PermissionPolicy(mode=mode))
                self.assertEqual(runtime.session_meta(spec), {"autoMode": auto, "yoloMode": yolo})
                self.assertEqual(runtime.check(spec).weakest("permissions.mode").enforced_by, enforced_by)
        features = runtime.features().features
        self.assertEqual(features["permissions.auto"].support, "native")
        self.assertNotIn("update.permission_mode", features)

    def test_grok_compacts_a_coordinator_at_80_percent_and_replaces_it_at_40(self):
        runtime = storm.load_runtime("grok_build")
        coordinator = c.SessionSpec(cwd="/work", orchestration="coordinator")
        self.assertEqual(runtime.session_env(coordinator), {"GROK_AUTO_COMPACT_THRESHOLD_PERCENT": "80"})
        self.assertEqual(runtime.session_env(c.SessionSpec(cwd="/work")), {})    # a thread: grok's own point
        entry = runtime.features().features["context.replace_at"]
        self.assertEqual((entry.support, entry.values), ("native", ("*:40%:inferred",)))

    def test_acp_check_refuses_auto_for_coordinator(self):
        runtime = storm.load_runtime("grok_build")
        for mode in ("auto", "bypass"):
            with self.subTest(mode), self.assertRaises(c.SpecRefused) as caught:
                runtime.check(c.SessionSpec(cwd="/work", orchestration="coordinator",
                                            tools=c.ToolPolicy(preset="read_only"),
                                            permissions=c.PermissionPolicy(mode=mode)))
            self.assertEqual(caught.exception.report.weakest("permissions.mode").support, "refused")


class RunningTests(unittest.TestCase):
    def test_a_cli_with_no_effort_option_reports_the_effort_it_was_launched_with(self):
        from services.cowork_agent.acp.session import AcpSession
        session = object.__new__(AcpSession)
        session.spec = c.SessionSpec(cwd="/work", model="m", effort="high")
        session._options, session._current_model = [], "m"
        self.assertEqual(session.running(), ("m", "high"))
        session.effort_option = "effort"
        self.assertEqual(session.running(), ("m", None))       # it has one: what the CLI says, nothing else


class ObservationTests(unittest.TestCase):
    def test_messages_and_prompt_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root, child = acp_native.transcript(home)
            with mock.patch.dict(os.environ, {"HOME": tmp, "GROK_HOME": str(home / ".grok")}):
                sessions = try_load_capability("sessions", agent="grok_build")
                self.assertIn(child, dict(sessions.history.runs(root)))
                messages = sessions.get_messages(child)
                self.assertEqual([m["data"]["role"] for m in messages], ["user", "assistant"])
                tool = messages[1]["parts"][0]["data"]
                self.assertEqual(tool["state"]["status"], "completed")
                prompts = try_load_capability("session_prompts", agent="grok_build").collect_session_prompts(child)
                self.assertEqual(prompts["prompts"][0]["text"], "question")
                self.assertEqual(prompts["prompts"][0]["tool_uses"], 1)


class AcpEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_cli_that_must_run_the_guard_hook_and_doesnt_is_never_opened_and_its_thread_says_why(self):
        kit = Kit()
        self.addAsyncCleanup(kit.close)
        runtime = storm.load_runtime("grok_build")
        fake = install("grok_build", kit.root / "bin", acp_native.cases()["no_guard"]())
        with mock.patch.dict(os.environ, {runtime.path_env: str(fake.path)}):
            engine = await storm.boot(providers=("grok_build",), listeners=[kit.recorder])
            kit.engine = engine
            sid = await engine.create_session(c.SessionSpec(cwd=str(kit.work)), agent="grok_build",
                                              role="plain", preset="plain_chat")
            await engine.deliver(sid, message(1, "hello"))
            event = await asyncio.wait_for(kit.recorder.seen("session", session_id=sid, reason="open_failed"), 20)
        self.assertFalse(event.data["retryable"])
        self.assertIn("didn't run XO's tool-guard hook", event.data["error"])
        self.assertNotIn("turn.started", kit.recorder.types(sid))

    async def test_in_auto_and_skip_the_cli_runs_without_xo_s_hook(self):
        for mode in ("auto", "bypass"):
            with self.subTest(mode):
                kit = Kit()
                runtime = storm.load_runtime("grok_build")
                fake = install("grok_build", kit.root / "bin", acp_native.cases()["own_mode"]())
                try:
                    with mock.patch.dict(os.environ, {runtime.path_env: str(fake.path)}):
                        engine = await storm.boot(providers=("grok_build",), listeners=[kit.recorder])
                        kit.engine = engine
                        spec = c.SessionSpec(cwd=str(kit.work), permissions=c.PermissionPolicy(mode=mode))
                        sid = await engine.create_session(spec, agent="grok_build", role="plain", preset="plain_chat")
                        await engine.deliver(sid, message(1, "hello"))
                        await asyncio.wait_for(kit.recorder.seen("turn.finished", session_id=sid), 20)
                finally:
                    await kit.close()
                self.assertFalse([run for run in fake.invocations() if "--plugin-dir" in run.get("argv", [])])
