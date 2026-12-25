"""The agy runtime (storm ch 04) against its fake CLI: XO's hook answers per
mode, the role prompt and hidden context, idle, interrupts, updates, plans,
sub-agents, the comms relay; and what it supports.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.antigravity.runtime import support
from services.cowork_agent.adapters.antigravity.runtime import core as agy_core
from services.cowork_agent.adapters.antigravity.runtime import env as agy_env
from services.cowork_agent.adapters.antigravity.runtime.core import AgyRuntime, effort_scale, models_from
from tests.fakes import agy, install as install_fake, scenario
from tests.fakes.host import ScriptedHost
from tests.test_agy_wire import CHILD

REPO = Path(__file__).resolve().parents[1]


class SupportTests(unittest.TestCase):
    def test_auto_is_native(self) -> None:
        features = support.features("1.4.10", auth_env=())
        self.assertEqual(features.features["permissions.auto"].support, "native")
        self.assertEqual(features.features["send_while_running"].behaviour, "queued")
        self.assertEqual(features.features["project_config_paths"].values, (".agents/**",))
        for mode in ("auto", "bypass"):
            with self.subTest(mode):
                report = support.check(c.SessionSpec(cwd="/", permissions=c.PermissionPolicy(mode=mode)))
                item = report.weakest("permissions.mode")
                self.assertEqual((item.support, item.enforced_by), ("native", "cli"))

    def test_what_agy_cant_do_is_refused(self) -> None:
        for spec in (c.SessionSpec(cwd="/", system_prompt=c.SystemPrompt(text="x", mode="replace")),
                     c.SessionSpec(cwd="/", isolation="isolated"), c.SessionSpec(cwd="/", fork=True, resume="x"),
                     c.SessionSpec(cwd="/", mcp_servers=(c.McpServer(name="s", transport="stdio", command=("x",)),)),
                     c.SessionSpec(cwd="/", orchestration="coordinator", permissions=c.PermissionPolicy(mode="auto"))):
            with self.assertRaises(c.SpecRefused):
                support.check(spec)

    def test_a_coordinator_compacts_past_its_replace_point_which_acp_alone_declares(self) -> None:
        # agy acp reports the window a share of it needs; print mode doesn't
        self.assertEqual(support.features("1.6.0", auth_env=(), transport="acp").features[
            "context.replace_at"].values, ("*:40%:inferred",))
        self.assertEqual(support.features("1.6.0", auth_env=()).features["context.replace_at"].support,
                         "unsupported")
        coordinator = agy_env.session_env(spec_env={}, socket=None, label="t", coordinator=True, environ={})
        self.assertEqual(coordinator[agy_env.COMPACT_ENV], "80%")
        # anyone else keeps agy's own point, and the person's own value never reaches agy
        thread = agy_env.session_env(spec_env={}, socket=None, label="t", environ={agy_env.COMPACT_ENV: "5%"})
        self.assertNotIn(agy_env.COMPACT_ENV, thread)

    def test_a_coordinator_is_read_only_by_the_host(self) -> None:
        report = support.check(c.SessionSpec(cwd="/", orchestration="coordinator", tools=c.ToolPolicy(
            preset="read_only", deny=("edit", "create", "delete", "web_fetch", "web_search", "worktree", "schedule")),
            permissions=c.PermissionPolicy(mode="deny_unasked")))
        for feature in ("orchestration", "permissions.mode", "tools.deny"):
            self.assertIn(report.weakest(feature).enforced_by, ("cli", "hook", "host"), feature)


class FindBinaryTests(unittest.TestCase):
    def test_agy_is_found_where_it_is_installed_when_the_servers_path_lacks_it(self) -> None:
        """A workspace installs agy in /opt/agy/bin, on the login shell's
        PATH but not the server's (seen on the owner's workspace)."""
        from services.cowork_agent.adapters.antigravity import lifecycle
        with tempfile.TemporaryDirectory() as tmp:
            installed = Path(tmp, "opt", "agy", "bin", "agy")
            installed.parent.mkdir(parents=True)
            installed.write_text("#!/bin/sh\n")
            installed.chmod(0o755)
            env = {"PATH": "/nonexistent", "HOME": str(Path(tmp, "home"))}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(lifecycle, "INSTALL_PLACES", (str(installed), "~/.local/bin/agy")):
                self.assertEqual(lifecycle.find_binary(), str(installed))
            local = Path(tmp, "home", ".local", "bin", "agy")
            local.parent.mkdir(parents=True)
            local.write_text("#!/bin/sh\n")
            local.chmod(0o755)
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(lifecycle, "INSTALL_PLACES", ("/nowhere/agy", "~/.local/bin/agy")):
                self.assertEqual(lifecycle.find_binary(), str(local))
            with mock.patch.dict(os.environ, {**env, "AGY_CLI_PATH": "/my/agy"}, clear=True):
                self.assertEqual(lifecycle.find_binary(), "/my/agy")
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(lifecycle, "INSTALL_PLACES", ("/nowhere/agy",)):
                self.assertEqual(lifecycle.find_binary(), "agy")


LIVE_MODELS = [("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"), ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
               ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"), ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)")]


class EffortOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        patch = mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": state.name})
        patch.start()
        self.addCleanup(patch.stop)

    async def _models(self, runtime: AgyRuntime, run) -> list[c.ModelInfo]:
        with mock.patch.object(runtime, "_run", side_effect=run), mock.patch.object(runtime, "binary", return_value="agy"), \
                mock.patch.object(agy_core, "_mtime_ns", return_value=1), \
                mock.patch.object(agy_core, "account_fingerprint", return_value=f"acct-{id(runtime)}"):
            return await runtime.models()

    async def test_the_levels_take_the_order_agys_acp_sessions_list_and_help_is_only_the_fallback(self) -> None:
        listed = json.dumps({"command": {"data": {"models": [{"id": i, "label": n} for i, n in LIVE_MODELS]}}})
        calls: list[list[str]] = []

        async def run(argv, **_kw):
            calls.append(argv[1:])
            return (0, listed) if argv[1:] == list(agy_core.MODELS_ARGV) else (0, "Usage: agy [options]\n")
        runtime = AgyRuntime()
        with self.assertLogs(agy_core.logger, "WARNING"):
            (found,) = await self._models(runtime, run)
        self.assertEqual(found.efforts, ("high", "xhigh", "medium", "low"))      # neither said: agy's listed order
        self.assertEqual(calls, [list(agy_core.MODELS_ARGV), ["--help"]])
        runtime._learn_order(("low", "high", "xhigh"))                           # an ACP session's thought_level options
        runtime._learn_order(("low", "medium", "high"))                          # another model's: merged in
        (found,) = await self._models(runtime, run)
        self.assertEqual((found.efforts, found.default_effort), (("low", "medium", "high", "xhigh"), "high"))
        self.assertEqual(len(calls), 2)                                          # the kept list, ranked again
        (found,) = await self._models(AgyRuntime(), run)                         # after a restart: the saved order
        self.assertEqual(found.efforts, ("low", "medium", "high", "xhigh"))
        self.assertEqual(calls[2:], [list(agy_core.MODELS_ARGV)])                # and no --help

    async def test_a_failed_model_list_reads_no_help(self) -> None:
        calls: list[list[str]] = []

        async def run(argv, **_kw):
            calls.append(argv[1:])
            return 1, ""
        with self.assertRaises(c.RuntimeFailure) as caught:
            await self._models(AgyRuntime(), run)
        self.assertEqual((caught.exception.code, calls), ("auth_required", [list(agy_core.MODELS_ARGV)]))


class ModelsTests(unittest.TestCase):
    def test_models_from_groups_levels(self) -> None:
        listed = {"command": {"data": {"models": [{"id": i, "label": n} for i, n in LIVE_MODELS]}}}
        (found,) = models_from("Fetching available models...\n" + json.dumps(listed))
        self.assertEqual((found.id, found.name, found.is_default), ("gemini-4-hydrogen", "Gemini 4 Hydrogen", True))
        self.assertEqual(found.efforts, ("high", "xhigh", "medium", "low"))      # no scale read: agy's listed order
        self.assertEqual([o.label for o in found.effort_options], ["High", "XHigh", "Medium", "Low"])
        self.assertEqual(found.default_effort, "high")
        scale = effort_scale("  --effort      Reasoning effort for the current CLI session (none|low|medium|high|xhigh|max)\n")
        self.assertEqual(scale, ("none", "low", "medium", "high", "xhigh", "max"))
        (ranked,) = models_from(json.dumps(listed), scale)                       # agy's own order: lowest first
        self.assertEqual([(o.id, o.label) for o in ranked.effort_options],
                         [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh")])
        self.assertEqual((ranked.default_effort, ranked.is_default), ("high", True))   # the default is still agy's
        self.assertEqual(effort_scale("Usage: agy [options]\n"), ())
        self.assertEqual(dict(found.aliases), {"gemini-4-hydrogen-high": "high", "gemini-4-hydrogen-xhigh": "xhigh",
                                               "gemini-4-hydrogen-medium": "medium", "gemini-4-hydrogen-low": "low"})

    def test_ids_agy_doesnt_label_as_levels_stay_models(self) -> None:
        rows = [("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"), ("claude-sonnet-4-6", "Claude Sonnet 4.6"),
                ("odd-high", "Odd"), ("x-low", "X (Low)"), ("x-max", "X Max")]
        listed = {"command": {"data": {"models": [{"id": i, "label": n} for i, n in rows]}}}
        found = models_from(json.dumps(listed))
        self.assertEqual([(m.id, m.takes_effort, m.efforts) for m in found],
                         [("gpt-oss-120b-medium", False, ()), ("claude-sonnet-4-6", False, ()), ("odd-high", False, ()),
                          ("x-low", False, ()), ("x-max", False, ())])
        self.assertEqual([m.is_default for m in found], [True, False, False, False, False])

    def test_agys_json_list(self) -> None:
        from tests.test_agy_wire import MODELS_JSON
        found = models_from("Fetching available models...\n" + json.dumps(MODELS_JSON))
        self.assertEqual([(m.id, m.name) for m in found], [
            ("gemini-3.8-flash", "Gemini 3.8 Flash"), ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)"),
            ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"), ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)")])
        self.assertEqual([m.takes_effort for m in found], [True, False, False, False])
        self.assertEqual(found[0].efforts, ("high", "medium", "low"))
        self.assertTrue(found[0].is_default and not any(m.is_default for m in found[1:]))

    def test_agys_text_list(self) -> None:
        found = models_from("Fetching available models...\n" + "\n".join(f"{i}\t{n}" for i, n in agy.MODELS))
        self.assertEqual([m.id for m in found][:2], ["gemini-3.8-flash", "claude-sonnet-4-6"])
        self.assertEqual(found[0].default_effort, "high")
        self.assertEqual(found[1].name, "Claude Sonnet 4.6 (Thinking)")

    def test_print_argv_uses_alias(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import argv as a
        (found,) = models_from("\n".join(f"{i}\t{n}" for i, n in LIVE_MODELS))
        spec = c.SessionSpec(cwd="/w")
        out = a.argv("agy", spec, mode="ask", resume=None, model="gemini-4-hydrogen", effort="low",
                     aliases=found.aliases)
        self.assertEqual(out[out.index("--model") + 1], "gemini-4-hydrogen-low")
        self.assertNotIn("--effort", out)
        out = a.argv("agy", spec, mode="ask", resume=None, model="other", effort="low")
        self.assertEqual((out[out.index("--model") + 1], out[out.index("--effort") + 1]), ("other", "low"))

    def test_print_argv_sends_the_default_levels_alias_for_a_base_model_with_no_effort(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import argv as a
        (found,) = models_from("\n".join(f"{i}\t{n}" for i, n in LIVE_MODELS))
        spec = c.SessionSpec(cwd="/w")

        def model(name, effort=None):
            out = a.argv("agy", spec, mode="ask", resume=None, model=name, effort=effort, aliases=found.aliases,
                         default_effort=found.default_effort)
            return out[out.index("--model") + 1], "--effort" in out
        self.assertEqual(model("gemini-4-hydrogen"), ("gemini-4-hydrogen-high", False))
        self.assertEqual(model("gemini-4-hydrogen", "xhigh"), ("gemini-4-hydrogen-xhigh", False))
        self.assertEqual(model("gemini-4-hydrogen-low"), ("gemini-4-hydrogen-low", False))     # already agy's own id


async def wait_for(events: list, kind: type, *, count: int = 1, timeout: float = 20) -> None:
    async def seen() -> None:
        while sum(isinstance(e, kind) for e in events) < count:
            await asyncio.sleep(0.02)
    await asyncio.wait_for(seen(), timeout)


class SessionCase(unittest.IsolatedAsyncioTestCase):
    """One agy session against the fake, speaking the contract."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.home = self.root / "home"
        self.brain = self.home / ".gemini" / "antigravity-cli" / "brain"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def run_session(self, steps: list | None = None, *, runs: list | None = None, spec: dict | None = None,
                          host: ScriptedHost | None = None, drive=None, listed: bool = False):
        body = {"runs": runs, "argv": agy.probes()} if runs is not None else scenario(steps or [], argv=agy.probes())
        fake = install_fake("agy", self.root / "bin", body)
        host = host or ScriptedHost(decide=lambda req: c.PermissionDecision(allow=True))
        env = {"AGY_CLI_PATH": str(fake.path), "HOME": str(self.home), "QUIRQ_STATE_ROOT": str(self.root / "state")}
        events: list[c.Event] = []
        with mock.patch.dict(os.environ, env):
            runtime = AgyRuntime()
            if listed:
                await runtime.models()              # agy's list already read, as the catalog warm-up does
            session = await runtime.open(c.SessionSpec(cwd=str(self.work), **(spec or {})), host,
                                         session_id="cse_agy_test")

            async def consume() -> None:
                async for ev in session.events():
                    events.append(ev)
            reader = asyncio.create_task(consume())
            try:
                if drive is None:
                    await session.send(c.UserInput(text="hello"))
                    await wait_for(events, c.SessionIdle)
                else:
                    await drive(session, events)
            finally:
                await asyncio.wait_for(session.close(), 20)
                await asyncio.wait_for(reader, 20)
        mismatches = [run.get("mismatch") for run in fake.invocations() if run.get("mismatch")]
        self.assertEqual(mismatches, [], "the fake saw something it didn't expect")
        return events, host, fake


START = [agy.init(), agy.user_message(), agy.step(0, "user_input")]


class RunningTests(SessionCase):
    async def test_running_is_the_model_and_level_agys_init_names(self) -> None:
        seen = []

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="hello"))
            await wait_for(events, c.SessionIdle)
            seen.append(session.running())
        await self.run_session([*START, *agy.text(2, "ok"), *agy.end("ok")],
                               spec={"model": "gemini-3.8-flash", "effort": "low"}, drive=drive)
        self.assertEqual(seen, [("gemini-3.8-flash", "low")])              # init's "gemini-3.8-flash-low"
        seen.clear()
        await self.run_session([*START, *agy.text(2, "ok"), *agy.end("ok")], drive=drive, listed=True)
        self.assertEqual(seen, [("gemini-3.8-flash", "low")])              # unpinned: agy's own choice, decoded


class ModeTests(SessionCase):
    async def test_agy_hook_native_in_auto_and_bypass(self) -> None:
        # agy 1.5.29: "allow" is no objection, so its own Auto asks only what it asks with no hook at all
        for mode, decision in (("auto", "allow"), ("bypass", "auto_approve")):
            with self.subTest(mode):
                events, host, _ = await self.run_session([
                    *START,
                    agy.pre_tool(2, "write_file", {"Path": str(self.home / ".gemini/settings.json"), "Content": "{}"},
                                 decision=decision),
                    *agy.text(3, "done"), *agy.end("done")],
                    spec={"permissions": c.PermissionPolicy(mode=mode)})
                self.assertEqual(host.permission_requests, [])
                self.assertFalse([e for e in events if isinstance(e, c.PermissionRequested)])

    async def test_agys_own_auto_and_bypass_decide_sub_agents_and_permission_asks(self) -> None:
        # XO's own rules for these are for the modes XO reviews; agy's Auto and Skip decide them itself
        for mode, decision in (("auto", "allow"), ("bypass", "auto_approve")):
            with self.subTest(mode):
                events, host, _ = await self.run_session([
                    *START,
                    agy.pre_tool(2, "invoke_subagent", {"Role": "Image", "TypeName": "image-generator", "Prompt": "x"},
                                 decision=decision),
                    agy.pre_tool(3, "define_subagent", {"Name": "dir-lister", "SystemPrompt": "list"},
                                 decision=decision),
                    agy.pre_tool(4, "ask_permission", {"Reason": "x"}, decision=decision),
                    *agy.text(5, "done"), *agy.end("done")],
                    spec={"permissions": c.PermissionPolicy(mode=mode)})
                self.assertEqual(host.permission_requests, [])
                self.assertFalse([e for e in events if isinstance(e, c.PermissionRequested)])

    async def test_agy_mcp_call_native_in_auto(self) -> None:
        server = c.McpServer(name="files", transport="http", url="http://127.0.0.1:9/mcp")
        _, host, _ = await self.run_session([
            *START, agy.pre_tool(2, "call_mcp_tool", {"ServerName": "xo_files", "ToolName": "lookup", "Arguments": {}},
                                 decision="allow"),
            *agy.text(3, "done"), *agy.end("done")],
            spec={"permissions": c.PermissionPolicy(mode="auto"), "mcp_servers": (server,)})
        self.assertEqual(host.permission_requests, [])

    async def test_in_auto_only_xos_own_comms_are_checked(self) -> None:
        comms = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:9/mcp", auto_approve=True,
                            terminal_tools=("reply",))
        events, host, _ = await self.run_session([
            *START,
            agy.pre_tool(2, "run_command", {"CommandLine": "curl -sI https://example.com"}, decision="allow"),
            agy.pre_tool(3, "write_file", {"Path": str(self.work / ".agents/hooks.json"), "Content": "{}"},
                         decision="allow"),
            agy.pre_tool(4, "call_mcp_tool", {"ServerName": "xo_xo_comms", "ToolName": "reply", "Arguments": {}},
                         decision="auto_approve"),
            agy.pre_tool(2, "call_mcp_tool", {"ServerName": "xo_xo_comms", "ToolName": "reply", "Arguments": {}},
                         conv=CHILD, decision="deny"),
            *agy.text(5, "done"), *agy.end("done")],
            spec={"permissions": c.PermissionPolicy(mode="auto"), "mcp_servers": (comms,)})
        self.assertEqual(host.permission_requests, [])
        self.assertFalse([e for e in events if isinstance(e, c.PermissionRequested)])

    async def test_accept_edits_takes_own_edits_and_asks_about_commands(self) -> None:
        events, host, _ = await self.run_session([
            *START,
            *agy.tool(2, "edit_file", {"Path": str(self.work / "a.py")}, args={"Path": str(self.work / "a.py"),
                                                                               "Target": "x", "Replacement": "y"}),
            *agy.tool(3, "run_command", {"CommandLine": "rm -rf build"}, decision="deny"),
            *agy.text(4, "ok"), *agy.end("ok")],
            spec={"permissions": c.PermissionPolicy(mode="accept_edits")},
            host=ScriptedHost(decide=lambda req: c.PermissionDecision(allow=False, message="not that")))
        self.assertEqual([(r.kind, r.command) for r in host.permission_requests], [("command", "rm -rf build")])
        self.assertEqual([e.status for e in events if isinstance(e, c.ToolFinished)], ["ok", "denied"])

    async def test_agy_hook_still_relays_in_auto(self) -> None:
        events, host, _ = await self.run_session([
            *START,
            {**agy.pre_tool(2, "ask_question", {"questions": [{"question": "Which color?", "options": ["Blue", "Green (Recommended)"],
                                                              "is_multi_select": False}]}, decision="deny")},
            agy.step(2, "tool", tool_name="ask_question"), agy.result("$reason")],
            spec={"permissions": c.PermissionPolicy(mode="auto")},
            host=ScriptedHost(answers={"0": "Green"}), drive=self.until_result)
        self.assertEqual(host.questions[0].questions[0]["question"], "Which color?")
        self.assertEqual([(o["label"], o.get("recommended", False)) for o in host.questions[0].questions[0]["options"]],
                         [("Blue", False), ("Green", True)])
        said = next(e for e in events if isinstance(e, c.TurnFinished)).text
        self.assertEqual(said, "XO asked the person. The person answered: Which color?: Green")
        self.assertEqual([(e.status, e.summary) for e in events if isinstance(e, c.ToolFinished)],
                         [("ok", "Which color?: Green")])

    async def until_result(self, session, events) -> None:
        await session.send(c.UserInput(text="hello"))
        await wait_for(events, c.TurnFinished)

    async def test_the_role_prompt_starts_the_conversation_and_context_rides_each_turn(self) -> None:
        events, _, _ = await self.run_session([
            agy.init(), agy.user_message(), agy.step(0, "user_input"), agy.session_start(),
            agy.pre_invocation("hello"), *agy.text(1, "$prompt"), agy.result("$context")],
            spec={"system_prompt": c.SystemPrompt(text="You are XO's thread."),
                  "orchestration": "coordinator", "permissions": c.PermissionPolicy(mode="deny_unasked"),
                  "tools": c.ToolPolicy(preset="read_only")},
            drive=lambda s, ev: self.send_with_context(s, ev))
        prompt = next(e for e in events if isinstance(e, c.TextDone)).text
        context = next(e for e in events if isinstance(e, c.TurnFinished)).text
        self.assertTrue(prompt.startswith("You are XO's thread."))
        self.assertIn("XO refuses edits", prompt)              # the coordinator addendum
        self.assertEqual(context, "XO: the wake reason")

    async def send_with_context(self, session, events) -> None:
        await session.send(c.UserInput(text="hello", context="XO: the wake reason"))
        await wait_for(events, c.TurnFinished)

    async def test_the_session_is_idle_only_once_agys_loop_has_nothing_running(self) -> None:
        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="hello"))
            await wait_for(events, c.SessionIdle)
        events, _, _ = await self.run_session([
            *START, *agy.text(1, "started it"), agy.stop(fully_idle=False), agy.result("started it"),
            {"sleep": 1}, agy.step(5, "system_message"), *agy.text(6, "it reported"), *agy.end("it reported")],
            drive=drive)
        kinds = [type(e).__name__ if not isinstance(e, c.TurnStarted) else f"TurnStarted:{e.origin}" for e in events
                 if isinstance(e, (c.TurnStarted, c.TurnFinished, c.SessionIdle))]
        # Not idle between the two turns (a sub-agent still works): only once the injected turn is over.
        self.assertEqual(kinds, ["TurnStarted:person", "TurnFinished", "TurnStarted:injected", "TurnFinished",
                                 "SessionIdle"])


    async def test_a_stop_hook_that_overtakes_its_turns_output_speaks_for_that_turn(self) -> None:
        """The hook comes on its own channel: agy's Stop for the injected turn could be heard before the line
        starting that turn was read, and the session went idle between the two turns (CI, 11-27)."""
        stops, heard = [], asyncio.Event()

        async def drive(session, events) -> None:
            dispatch, on_hook = session._dispatch, session.on_hook

            async def late(raw: bytes) -> None:
                if b'"system_message"' in raw:
                    await heard.wait()              # the reader is behind: the injected turn's Stop comes first
                await dispatch(raw)

            async def hook(event, payload):
                answer = await on_hook(event, payload)
                if event == "Stop":
                    stops.append(payload.get("fullyIdle"))
                    if len(stops) == 2:
                        heard.set()
                return answer
            with mock.patch.object(session, "_dispatch", late), mock.patch.object(session, "on_hook", hook):
                await session.send(c.UserInput(text="hello"))
                await wait_for(events, c.SessionIdle)
        events, _, _ = await self.run_session([
            *START, *agy.text(1, "started it"), agy.stop(fully_idle=False), agy.result("started it"),
            agy.step(5, "system_message"), *agy.text(6, "it reported"), *agy.end("it reported")], drive=drive)
        kinds = [type(e).__name__ if not isinstance(e, c.TurnStarted) else f"TurnStarted:{e.origin}" for e in events
                 if isinstance(e, (c.TurnStarted, c.TurnFinished, c.SessionIdle))]
        self.assertEqual(stops, [False, True])
        self.assertEqual(kinds, ["TurnStarted:person", "TurnFinished", "TurnStarted:injected", "TurnFinished",
                                 "SessionIdle"])


class UsageReportTests(SessionCase):
    async def test_a_used_up_window_is_said_once_by_its_group_qualified_name(self) -> None:
        """agy has a weekly and a 5-hour window per model group: a turn's
        report names its window with its group (``gemini_models.weekly``), as
        the advisory's read does, so the two are one window there. agy says
        no status below 100 % (how near is too near is the engine's to say,
        from the share used): only a used-up window is reported, once."""
        from services.cowork_agent.adapters.antigravity.runtime import account

        async def no_read() -> None:
            return None

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="hello"))
            await wait_for(events, c.SessionIdle)
            session._usage_refresh = no_read                        # the guard below is what agy said
            for left in ("15%", "0%", "0%"):
                session._guard.update(account.parse_usage(
                    f"Gemini Models\tWeekly Limit Remaining\t{left}\t2999-01-01T00:00:00Z\n"
                    "Claude and GPT models\tWeekly Limit Remaining\t100%\t2999-01-01T00:00:00Z\n"))
                session._refresh_usage_later()
                await session._usage_task
            await asyncio.sleep(0.1)
        events, _, _ = await self.run_session([*START, *agy.text(1, "hi"), *agy.end("hi")], drive=drive)
        said = [e for e in events if isinstance(e, c.RateLimit)]
        self.assertEqual([(e.status, e.window, e.utilization, e.resets_at) for e in said],
                         [("limited", "gemini_models.weekly", 1.0, "2999-01-01T00:00:00Z")])


class LifecycleTests(SessionCase):
    async def test_a_conversation_agy_doesnt_have_is_not_replaced_silently(self) -> None:
        fake = install_fake("agy", self.root / "bin", scenario([agy.init("99999999-9999-4999-8999-999999999999")],
                                                               argv=agy.probes()))
        env = {"AGY_CLI_PATH": str(fake.path), "HOME": str(self.home), "QUIRQ_STATE_ROOT": str(self.root / "state")}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(c.RuntimeFailure) as caught:
                await AgyRuntime().open(c.SessionSpec(cwd=str(self.work), resume=agy.CONV), ScriptedHost(),
                                        session_id="cse_agy_missing")
        self.assertEqual(caught.exception.code, "session_not_found")
        self.assertEqual(fake.invocations()[-1]["argv"][-3:], ["--conversation", agy.CONV, "--print="])

    async def test_an_update_starts_agy_again_on_the_conversation(self) -> None:
        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="one"))
            await wait_for(events, c.SessionIdle)
            report = await session.update(model="gemini-3.8-flash-high", effort="high")
            self.assertEqual({i.support for i in report.items}, {"emulated"})
            await session.send(c.UserInput(text="two"))
            await wait_for(events, c.SessionIdle, count=2)
        _, _, fake = await self.run_session(runs=[
            [*START, *agy.text(1, "one"), *agy.end("one")],
            [agy.init(), agy.user_message(), *agy.text_turn("two", first=3)]], drive=drive)
        argvs = [run["argv"] for run in fake.invocations() if "--input-format" in run["argv"]]
        self.assertEqual(len(argvs), 2)
        self.assertIn("gemini-3.8-flash-high", argvs[1])
        self.assertEqual(argvs[1][argvs[1].index("--conversation") + 1], agy.CONV)

    async def test_an_approved_plan_leaves_plan_mode_and_is_carried_out(self) -> None:
        plan = "1. write hello.txt\n2. test it"

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="plan it"))
            await wait_for(events, c.SessionIdle)
        events, host, fake = await self.run_session(runs=[
            [*START, agy.pre_tool(2, "write_file", {"Path": f"/nowhere/brain/{agy.CONV}/plan.md", "Content": plan,
                                                    "ArtifactMetadata": {"RequestFeedback": True}}),
             *agy.tool(3, "write_file", {"Path": str(self.work / "hello.txt")}, decision="deny",
                       args={"Path": str(self.work / "hello.txt"), "Content": "hi"}),
             *agy.text(4, "Here is the plan."), *agy.end("Here is the plan.")],
            [agy.init(), expect_text("The person approved your plan. Carry it out now."),
             *agy.text_turn("done", first=6)]],
            spec={"permissions": c.PermissionPolicy(mode="plan")}, drive=drive)
        asked = [r for r in host.permission_requests if r.kind == "plan"]
        self.assertEqual([r.plan for r in asked], [plan])
        argvs = [run["argv"] for run in fake.invocations() if "--input-format" in run["argv"]]
        self.assertIn("--mode", argvs[0])
        self.assertNotIn("--mode", argvs[1])
        self.assertEqual([e.origin for e in events if isinstance(e, c.TurnStarted)], ["person", "system"])

    async def test_a_sub_agents_steps_come_from_its_transcript(self) -> None:
        logs = self.brain / CHILD / ".system_generated" / "logs"
        child = [
            {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "go"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "make"}}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "ok"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "built"}]
        spawn = agy.step(2, "subagent", tool_name="invoke_subagent", subagent_info={"subagents": [{
            "type_name": "self", "role": "Builder", "conversation_id": CHILD, "initial_prompt": "make"}]})
        written = {"write": {"path": str(logs / "transcript_full.jsonl"),
                             "text": "".join(json.dumps(s) + "\n" for s in child)}}

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="go"))
            await wait_for(events, c.RunFinished)
            await wait_for(events, c.SessionIdle)
        events, _, _ = await self.run_session([
            *START, agy.step(2, "tool", state="ACTIVE", tool_name="invoke_subagent",
                             tool_info={"name": "invoke_subagent", "parameters": {"Role": "Builder"}}),
            agy.pre_tool(2, "invoke_subagent", {"Role": "Builder", "TypeName": "self", "Prompt": "make"}),
            spawn, written, {"sleep": 1.5}, *agy.text(4, "it built"), *agy.end("it built")], drive=drive)
        runs = [e for e in events if e.run == CHILD]
        self.assertEqual([type(e).__name__ for e in runs if not isinstance(e, c.RunProgress)],
                         ["RunStarted", "ToolStarted", "ToolFinished", "RunFinished"])
        self.assertEqual(next(e for e in runs if isinstance(e, c.RunFinished)).status, "completed")


def expect_text(words: str) -> dict:
    from tests.fakes import expect
    return expect({"event": "user", "message": {"content": words}})


class _McpServer:
    """A Streamable-HTTP MCP server with one tool, in a thread; it records
    each request's bearer token."""

    def __init__(self) -> None:
        import http.server
        import threading
        seen = self.seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.headers.get("Authorization"), body.get("method")))
                if "id" not in body:
                    self.send_response(202)
                    self.end_headers()
                    return
                result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                         "serverInfo": {"name": "t", "version": "1"}},
                          "tools/list": {"tools": [{"name": "reply", "inputSchema": {"type": "object"}}]},
                          "tools/call": {"content": [{"type": "text", "text": json.dumps({"ok": True})}],
                                         "isError": False}}.get(body["method"], {})
                data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class RelayTests(SessionCase):
    async def test_comms_go_through_xos_relay_with_the_token_kept_in_xo(self):
        server = _McpServer()
        self.addCleanup(server.close)
        comms = c.McpServer(name="xo_comms", transport="http", url=server.url, bearer_env="XO_COMMS_TOKEN",
                            env={"XO_COMMS_TOKEN": "tok-secret-123"}, auto_approve=True, terminal_tools=("reply",))
        events, host, fake = await self.run_session([
            *START,
            agy.pre_tool(2, "call_mcp_tool", {"ServerName": "xo_xo_comms", "ToolName": "reply",
                                              "Arguments": {"text": "hi"}}),
            {"mcp": {"server": "xo_comms", "tool": "reply", "arguments": {"text": "hi"}, "conversation": agy.CONV},
             "bind": {"ok": "ok"}},
            *agy.text(3, "replied"), *agy.end("replied")],
            spec={"permissions": c.PermissionPolicy(mode="auto"), "mcp_servers": (comms,)})
        self.assertEqual(host.permission_requests, [])
        self.assertIn(("Bearer tok-secret-123", "tools/call"), server.seen)
        run = next(r for r in fake.invocations() if "--input-format" in r["argv"])
        self.assertNotIn("tok-secret-123", json.dumps(run["env"]))        # never in agy's env
        self.assertEqual(run["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertTrue(run["env"]["XO_AGY_SOCKET"].endswith("/agy.sock"))
        installed = json.loads((self.home / ".gemini/config/plugins/xo/mcp_config.json").read_text())
        self.assertEqual(list(installed["mcpServers"]), ["xo_comms"])

    async def test_the_tools_that_end_a_turn_are_loaded_up_front_and_called_directly(self):
        """agy gives the model a tool marked ``antigravity/alwaysLoad`` by its
        own name, so its first call is one step, not a read of its schema and
        then call_mcp_tool (seen live)."""
        server = _McpServer()
        self.addCleanup(server.close)
        comms = c.McpServer(name="xo_comms", transport="http", url=server.url, bearer_env="XO_COMMS_TOKEN",
                            env={"XO_COMMS_TOKEN": "tok"}, auto_approve=True, terminal_tools=("reply",))
        events, host, fake = await self.run_session([
            *START,
            agy.pre_tool(2, "mcp_xo_xo_comms_reply", {"text": "hi", "toolSummary": "Reply to the person"}),
            {"mcp": {"server": "xo_comms", "tool": "reply", "arguments": {"text": "hi"}, "conversation": agy.CONV},
             "bind": {"ok": "ok"}},
            agy.step(2, "tool", tool_name="mcp_xo_xo_comms_reply",
                     tool_info={"name": "mcp_xo_xo_comms_reply", "parameters": {"text": "hi"}, "output": "ok"}),
            *agy.text(3, "replied"), *agy.end("replied")],
            spec={"permissions": c.PermissionPolicy(mode="ask"), "mcp_servers": (comms,)})
        self.assertEqual(host.permission_requests, [])            # auto-approved as an MCP call of its server
        listed = next(r["mcp"][0]["listed"] for r in fake.invocations() if r.get("mcp"))
        self.assertEqual(listed, [{"name": "reply", "inputSchema": {"type": "object"},
                                   "_meta": {"antigravity/alwaysLoad": True}}])
        started = next(e for e in events if isinstance(e, c.ToolStarted))
        self.assertEqual((started.kind, started.tool, started.target), ("mcp", "xo_comms/reply", "xo_comms/reply"))


class ReviewFixTests(SessionCase):
    """What the independent review found (2026-10-29), each pinned."""

    async def test_only_sub_agents_xo_can_see_are_started_and_agys_setup_is_never_written(self) -> None:
        events, host, _ = await self.run_session([
            *START,
            agy.pre_tool(2, "invoke_subagent", {"Role": "R", "TypeName": "self", "Prompt": "x"},
                         decision="auto_approve"),
            agy.pre_tool(3, "invoke_subagent", {"Role": "R", "TypeName": "my_custom", "Prompt": "x"}, decision="deny"),
            agy.pre_tool(4, "browser_subagent", {"Task": "x"}, decision="deny"),
            agy.pre_tool(5, "write_file", {"Path": str(self.home / ".gemini/config/plugins/xo/hooks.json"),
                                           "Content": "{}"}, decision="deny"),
            agy.pre_tool(6, "write_file", {"Content": "where?"}, decision="deny"),
            *agy.text(7, "ok"), *agy.end("ok")],
            spec={"permissions": c.PermissionPolicy(mode="ask")},
            host=ScriptedHost(decide=lambda req: c.PermissionDecision(allow=True)))
        self.assertEqual([r.kind for r in host.permission_requests], ["subagent"])
        reasons = [e.decision.message for e in events
                   if isinstance(e, c.PermissionResolved) and not e.decision.allow]
        self.assertTrue(any("~/.gemini/**" in r for r in reasons), reasons)
        self.assertTrue(any("can't tell which file" in r for r in reasons), reasons)

    async def test_a_session_grant_covers_the_same_url_only(self) -> None:
        def decide(req: c.PermissionRequest) -> c.PermissionDecision:
            return c.PermissionDecision(allow=True, scope="session")
        _, host, _ = await self.run_session([
            *START,
            agy.pre_tool(2, "read_url_content", {"Url": "https://a.example"}),
            agy.pre_tool(3, "read_url_content", {"Url": "https://a.example"}),
            agy.pre_tool(4, "read_url_content", {"Url": "https://b.example"}),
            *agy.text(5, "ok"), *agy.end("ok")], host=ScriptedHost(decide=decide))
        self.assertEqual([r.url for r in host.permission_requests], ["https://a.example", "https://b.example"])

    async def test_an_interrupt_ends_queued_messages_as_interrupted_turns(self) -> None:
        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="one"))
            await session.send(c.UserInput(text="two"))
            await wait_for(events, c.ToolStarted)
            await session.interrupt()
            await wait_for(events, c.SessionIdle)
        events, _, _ = await self.run_session(runs=[[
            *START, agy.step(2, "tool", state="ACTIVE", tool_name="run_command",
                             tool_info={"name": "run_command", "parameters": {"CommandLine": "sleep 60"}}),
            agy.pre_tool(2, "run_command", {"CommandLine": "sleep 60"}), agy.stops_on_sigint(), {"sleep": 60}]],
            drive=drive)
        finished = [(e.status, e.error) for e in events if isinstance(e, c.TurnFinished)]
        self.assertEqual(finished, [("interrupted", None), ("interrupted", "agy was stopped before it started this "
                                                                           "message")])
        self.assertEqual(sum(isinstance(e, c.SessionIdle) for e in events), 1)

    async def test_without_agys_stop_hook_the_input_still_ends(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import session as agy_session
        with mock.patch.object(agy_session, "STOP_WAIT_S", 0.3):
            events, _, _ = await self.run_session([*START, *agy.text(1, "done"), agy.result("done")])
        self.assertEqual(sum(isinstance(e, c.SessionIdle) for e in events), 1)


class RelayPeerTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_relay_agy_didnt_start_is_refused(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime.hooks import HookServer

        class Handler:
            hellos: list = []

            async def on_hook(self, event, payload):
                return {}

            def relay_parent(self):
                return 1                           # not this test's process

            def on_mcp_hello(self, server):
                self.hellos.append(server)

            async def on_mcp(self, server, message):
                return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}
        with tempfile.TemporaryDirectory() as tmp:
            handler = Handler()
            server = HookServer(Path(tmp) / "run", handler, label="test")
            await server.start()
            reader, writer = await asyncio.open_unix_connection(server.path)
            writer.write(json.dumps({"v": 1, "type": "mcp_hello", "server": "xo_comms"}).encode() + b"\n")
            await writer.drain()
            self.assertEqual(await reader.read(), b"")      # closed without a word
            writer.close()
            await server.close()
        self.assertEqual(handler.hellos, [])


class SecondReviewTests(SessionCase):
    """What the second review found (2026-10-29), each pinned."""

    async def test_a_background_sub_agents_end_doesnt_end_the_input_before_agy_wakes_the_root(self) -> None:
        logs = self.brain / CHILD / ".system_generated" / "logs"
        child = [{"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "go"},
                 {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"}]
        spawn = agy.step(2, "subagent", tool_name="invoke_subagent", subagent_info={"subagents": [{
            "type_name": "self", "role": "Worker", "conversation_id": CHILD, "initial_prompt": "go"}]})

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="go"))
            await wait_for(events, c.SessionIdle)
        events, _, _ = await self.run_session([
            *START, agy.step(2, "tool", state="ACTIVE", tool_name="invoke_subagent",
                             tool_info={"name": "invoke_subagent", "parameters": {"Role": "Worker"}}),
            agy.pre_tool(2, "invoke_subagent", {"Role": "Worker", "TypeName": "self", "Prompt": "go"}),
            spawn, *agy.text(3, "started"), agy.stop(fully_idle=False), agy.result("started"),
            {"write": {"path": str(logs / "transcript_full.jsonl"), "text": "".join(json.dumps(x) + "\n"
                                                                                  for x in child)}},
            {"sleep": 1.5}, agy.step(5, "system_message"), *agy.text(6, "it reported"), *agy.end("it reported")],
            drive=drive)
        kinds = [type(e).__name__ for e in events]
        self.assertEqual(kinds.count("SessionIdle"), 1)
        self.assertGreater(kinds.index("SessionIdle"), len(kinds) - 1 - kinds[::-1].index("TurnFinished"))
        self.assertEqual([e.origin for e in events if isinstance(e, c.TurnStarted)], ["person", "injected"])

    async def test_an_explicit_not_idle_keeps_the_input_open(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import session as agy_session

        async def drive(session, events) -> None:
            await session.send(c.UserInput(text="go"))
            await wait_for(events, c.TurnFinished)
            await asyncio.sleep(0.8)
        with mock.patch.object(agy_session, "STOP_WAIT_S", 0.3):
            events, _, _ = await self.run_session([*START, *agy.text(1, "x"), agy.stop(fully_idle=False),
                                                   agy.result("x")], drive=drive)
        self.assertFalse(any(isinstance(e, c.SessionIdle) for e in events))

    async def test_mcp_and_question_deny_refs_apply(self) -> None:
        comms = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:9/mcp", auto_approve=True)
        events, host, _ = await self.run_session([
            *START,
            agy.pre_tool(2, "call_mcp_tool", {"ServerName": "xo_xo_comms", "ToolName": "reply", "Arguments": {}},
                         decision="deny"),
            agy.pre_tool(3, "call_mcp_tool", {"ServerName": "xo_xo_comms", "ToolName": "react", "Arguments": {}}),
            agy.pre_tool(4, "ask_question", {"questions": [{"question": "?"}]}, decision="deny"),
            *agy.text(5, "ok"), *agy.end("ok")],
            spec={"permissions": c.PermissionPolicy(mode="auto"), "mcp_servers": (comms,),
                  "tools": c.ToolPolicy(deny=("mcp:xo_comms/reply", "ask_user"))})
        self.assertEqual(host.questions, [])
        self.assertEqual(len([e for e in events if isinstance(e, c.PermissionResolved) and not e.decision.allow]), 2)


class RelayOncePerNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_second_relay_for_a_name_is_refused(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import install as inst
        from services.cowork_agent.adapters.antigravity.runtime.hooks import HookServer

        class Handler:
            def __init__(self) -> None:
                self.up: set = set()

            async def on_hook(self, event, payload):
                return {}

            def relay_parent(self):
                return os.getpid()                 # the relays below are this test's children

            def on_mcp_hello(self, server):
                if server in self.up:
                    return False
                self.up.add(server)
                return True

            async def on_mcp(self, server, message):
                return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"tools": [{"name": "t"}]}}
        with tempfile.TemporaryDirectory() as tmp:
            server = HookServer(Path(tmp) / "run", Handler(), label="test")
            await server.start()
            env = {**os.environ, "XO_AGY_SOCKET": server.path}
            script = str(inst.SOURCE / "xo_agy_mcp.py")
            ask = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"

            async def relay() -> bytes:
                proc = await asyncio.create_subprocess_exec(sys.executable, "-I", script, "xo_comms", env=env,
                                                            stdin=asyncio.subprocess.PIPE,
                                                            stdout=asyncio.subprocess.PIPE)
                proc.stdin.write(ask.encode())
                await proc.stdin.drain()
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), 5)
                finally:
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                    await proc.wait()
                return line
            first = await relay()
            second = await relay()
            await server.close()
        self.assertEqual(json.loads(first)["result"]["tools"], [{"name": "t"}])
        self.assertEqual(second, b"")                # refused: the relay ends without an answer


class ThinkingOrderTests(SessionCase):
    """agy prints no thinking: the runtime reads it from the transcript.
    It must reach storm before the step's text, or the chat shows the
    answer under "thought" (the presenter takes a text block that thinking
    follows for narration). Seen live: a final step's thinking came after
    its text, and the turn had no answer."""

    def transcript(self, *entries: dict) -> dict:
        logs = self.brain / agy.CONV / ".system_generated" / "logs"
        return {"write": {"path": str(logs / "transcript_full.jsonl"),
                          "text": "".join(json.dumps(e) + "\n" for e in entries)}}

    @staticmethod
    def planned(index: int, text: str, thinking: str) -> dict:
        return {"step_index": index, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "content": text, "thinking": thinking}

    @staticmethod
    def blocks(events: list) -> list[tuple[str, str]]:
        """The turn as the chat lays it out: (type, text or first thinking line)."""
        from services.cowork_agent.storm.store import StoredEvent
        from services.cowork_agent.storm.stream import present
        stored, n = [], 0
        for e in events:
            if isinstance(e, c.TextDone):
                kind, data = "step.text", {"block_id": e.block_id, "text": e.text}
            elif isinstance(e, c.ThinkingDone):
                kind, data = "step.thinking", {"block_id": e.block_id, "steps": list(e.steps)}
            elif isinstance(e, c.TurnFinished):
                kind, data = "turn.finished", {"status": e.status}
            else:
                continue
            n += 1
            stored.append(StoredEvent(n, "2026-10-30T10:00:00Z", kind, data, session_id="cse_agy_test",
                                      turn_id="turn_1"))
        return [(b["type"], b.get("text") or (b.get("steps") or [""])[0]) for b in present(stored)]

    async def test_a_final_steps_thinking_comes_before_its_text_and_the_text_is_the_answer(self) -> None:
        events, _, _ = await self.run_session([
            *START, self.transcript(self.planned(1, "tick", "The schema wants a tick.")),
            *agy.text(1, "tick"), *agy.end("tick")])
        self.assertEqual(self.blocks(events), [("thinking", "The schema wants a tick."), ("answer", "tick")])

    async def test_a_step_written_to_the_transcript_just_after_its_line_still_thinks_first(self) -> None:
        events, _, _ = await self.run_session([
            *START, *agy.text(1, "tick"), {"sleep": 0.3},
            self.transcript(self.planned(1, "tick", "Late but in time.")), *agy.end("tick")])
        self.assertEqual(self.blocks(events), [("thinking", "Late but in time."), ("answer", "tick")])

    async def test_thinking_that_turns_up_after_its_text_is_dropped_never_shown_after_the_answer(self) -> None:
        from services.cowork_agent.adapters.antigravity.runtime import session as agy_session
        with mock.patch.object(agy_session, "THINKING_WAIT_S", 0.2):
            events, _, _ = await self.run_session([
                *START, *agy.text(1, "tick"), {"sleep": 0.8},
                self.transcript(self.planned(1, "tick", "Too late.")), *agy.end("tick")])
        self.assertEqual(self.blocks(events), [("answer", "tick")])

    async def test_each_steps_thinking_comes_before_that_steps_text(self) -> None:
        events, _, _ = await self.run_session([
            *START, self.transcript(self.planned(1, "Looking.", "First, look.")), *agy.text(1, "Looking."),
            self.transcript(self.planned(1, "Looking.", "First, look."), self.planned(2, "Found it.", "Then say.")),
            *agy.text(2, "Found it."), *agy.end("Found it.")])
        self.assertEqual(self.blocks(events), [("thinking", "First, look."), ("narration", "Looking."),
                                               ("thinking", "Then say."), ("answer", "Found it.")])


class ImportBoundaryTests(unittest.TestCase):
    def test_runtime_imports_no_fastapi_no_storm_no_other_agent(self) -> None:
        code = (
            "import sys\n"
            "import services.cowork_agent.adapters.antigravity.runtime\n"
            "import services.cowork_agent.adapters.antigravity.oneshot_prompt\n"
            "ours = ('antigravity', 'contract', 'loader', 'env_whitelist', 'cli_status', 'base', 'questions', 'describe_once', 'kept_check',\n"
            "        'wording')\n"
            "bad = [m for m in sys.modules if m.split('.')[0] in ('fastapi', 'starlette')\n"
            "       or m.startswith('services.cowork_agent.storm')\n"
            "       or (m.startswith('services.cowork_agent.adapters.') and m.split('.')[3] not in ours)]\n"
            "print(bad)\n")
        out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
