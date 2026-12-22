"""Storm's presets (design ch 10): each preset's spec, read against a runtime's
feature list and checked by its runtime, never by its name.

The runtime here is claude's (the one B2 built): its real feature list, its
``check()`` with the engine's own ``requires`` rule, and the argv it builds.
A synthetic feature list checks that the thread setting supplies its default.
"""

from __future__ import annotations

import dataclasses
import json
import re
import unittest
from importlib import resources
from pathlib import Path

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.claude_code.runtime import support
from services.cowork_agent.adapters.contract import REVIEWED_BY_HOST
from services.cowork_agent.adapters.loader import load_capability
from services.cowork_agent.adapters.opencode.runtime.config import session_config
from services.cowork_agent.registry.agent_registry import all_agents
from services.cowork_agent.storm import composio, presets
from services.cowork_agent.storm.engine import runtime_providers
from services.cowork_agent.storm.engine.engine import _admit
from services.cowork_agent.storm.presets import Intelligence, PresetContext, PresetRefused
from services.cowork_agent.storm.presets.common import intended_effort, thread_mode
from services.cowork_agent.storm.review import Action, PolicyContext, SessionRef, decide
from services.cowork_agent.storm.review.paths import Places
from tests.test_agy_wire import SKIP_FLAGS as AGY_SKIP_FLAGS, argv_for as agy_argv_for
from tests.test_claude_runtime import SKIP_FLAGS, argv_for
from tests.test_codex_runtime import SKIP_FLAGS as CODEX_SKIP_FLAGS, app_server_for

CLAUDE = support.features("2.1.301")
#: The same runtime, but without a native auto mode (as a runtime whose CLI holds it back).
NO_AUTO = dataclasses.replace(CLAUDE, features={k: v for k, v in CLAUDE.features.items() if k != "permissions.auto"})
#: Each runtime's own command-line builder and how its line says "bypass": a
#: runtime added without one fails the skip-flag test below (ch 15 §8: "the
#: three runtimes"). codex's line is its app-server's argv and the thread's
#: parameters (every session setting travels in ``thread/start``); an ACP
#: runtime's is its argv and the session's meta (``session/new``).
ACP_SKIP_FLAGS = ("--yolo",)


def acp_line_for(agent: str):
    runtime = load_capability("runtime", agent=agent).runtime()

    def line(spec: c.SessionSpec) -> list[str]:
        session = {"meta": runtime.session_meta(spec)}
        return [*runtime.arguments(spec), json.dumps(session)]
    return line


def acp_bypassed(argv: list[str]) -> bool:
    session = json.loads(argv[-1])
    return any(flag in argv for flag in ACP_SKIP_FLAGS) or session["meta"].get("yoloMode") is True


def opencode_line(spec: c.SessionSpec) -> list[str]:
    # opencode's argv is only `acp`: its approvals live in the session config (the ask rule) and the mode
    config = session_config(spec, plugin=None, prompt_file=None, role="")
    return ["acp", json.dumps({"mode": spec.permissions.mode, "config": config})]


def opencode_bypassed(argv: list[str]) -> bool:
    line = json.loads(argv[-1])
    asks = {"action": "*", "resource": "*", "effect": "ask"} in line["config"].get("permissions", [])
    return any(flag in argv for flag in ACP_SKIP_FLAGS) or line["mode"] == "bypass" or \
        (line["mode"] in REVIEWED_BY_HOST and not asks)


ARGV = {"claude_code": (argv_for, lambda argv: argv[argv.index("--permission-mode") + 1] == "bypassPermissions"),
        "codex": (app_server_for, lambda argv: '"approvalPolicy": "never"' in argv[-1]),
        # agy's line never says bypass: XO's hook answers every call (its mode lives there)
        "antigravity": (agy_argv_for, lambda argv: any(flag in argv for flag in AGY_SKIP_FLAGS)),
        "grok_build": (acp_line_for("grok_build"), acp_bypassed),
        "opencode": (opencode_line, opencode_bypassed)}
COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:5302/mcp/space-comms",
                    bearer_env="XO_COMMS_TOKEN", auto_approve=True, terminal_tools=("reply", "update_status"))


#: A model whose catalog was read: it lists the efforts the presets ask for.
READ = Intelligence(efforts=("low", "medium", "high"), default_effort="high")


def ctx(preset: str, **kw) -> PresetContext:
    kw.setdefault("comms", COMMS)
    return PresetContext(preset=preset, agent=kw.pop("agent", "some_agent"), cwd=kw.pop("cwd", "/projects/app"), **kw)


def build(preset: str, features: c.FeatureList = CLAUDE, **kw) -> presets.PresetResult:
    return presets.build(ctx(preset, **kw), features)


class PresetSpecTests(unittest.TestCase):
    def test_every_preset_passes_the_runtimes_check_with_what_it_requires(self) -> None:
        cases = {"plain_chat": (), "workspace_coordinator": ("mcp_servers",),
                 "project_coordinator": ("orchestration", "tools.deny", "permissions.mode"),
                 "thread": ("mcp_servers",), "job": ("mcp_servers",),
                 "try": ("mcp_servers", "orchestration", "tools.deny", "permissions.mode")}
        for name, requires in cases.items():
            with self.subTest(name):
                result = build(name)
                self.assertEqual(result.requires, requires)
                report = _admit(support, result.spec, result.requires, "some_agent")   # the engine's own rule
                for feature in requires:
                    self.assertIn(report.weakest(feature).enforced_by, ("cli", "host"), feature)

    def test_shared_defaults(self) -> None:
        for name in presets.PRESETS:
            with self.subTest(name):
                spec = build(name).spec
                self.assertEqual((spec.isolation, spec.thinking, spec.runs_detail, spec.persist, spec.fork,
                                  spec.strict, spec.limits), ("user", "summary", "steps", True, False, False,
                                                              c.CliLimits()))
                self.assertFalse(spec.env)                  # a preset never carries a token or any secret
                self.assertTrue(all(not s.env for s in spec.mcp_servers))

    def test_roles(self) -> None:
        self.assertEqual({n: build(n).role for n in presets.PRESETS},
                         {"plain_chat": "plain", "workspace_coordinator": "workspace-coordinator",
                          "project_coordinator": "project-coordinator", "thread": "thread", "job": "thread",
                          "try": "thread"})

    def test_a_project_coordinator_is_read_only_with_comms_its_only_server(self) -> None:
        spec = build("project_coordinator", intelligence=READ).spec
        self.assertEqual((spec.orchestration, spec.permissions.mode, spec.tools.preset),
                         ("coordinator", "deny_unasked", "read_only"))
        self.assertEqual(spec.tools.allow, ("read", "search", "list", "shell:git log", "shell:git show",
                                            "shell:ls", "mcp:xo_comms/*"))
        self.assertEqual(spec.tools.deny, ("edit", "create", "delete", "web_fetch", "web_search",
                                           "worktree", "schedule"))
        self.assertEqual(spec.mcp_servers, (COMMS,))
        self.assertEqual(spec.effort, "low")
        self.assertEqual(spec.system_prompt.mode, "append")

    def test_the_workspace_coordinator_works_like_a_thread(self) -> None:
        """12-18/12-21: it runs the Space, so it has a thread's tools and mode
        (the CLI's auto mode decides its file and shell actions), not a
        coordinator's read-only set; it thinks more than a project coordinator."""
        spec = build("workspace_coordinator", intelligence=READ).spec
        self.assertEqual((spec.orchestration, spec.permissions.mode, spec.tools.preset, spec.tools.deny),
                         ("none", "auto", "standard", ()))
        self.assertEqual(spec.mcp_servers, (COMMS,))
        self.assertEqual(spec.effort, "medium")
        self.assertEqual(spec.system_prompt.mode, "append")
        argv = argv_for(build("workspace_coordinator").spec)
        self.assertNotIn("--disallowedTools", argv)

    def test_a_claude_project_coordinator_allows_exactly_the_read_set_and_comms(self) -> None:
        # §0.92: claude's own allow list, exactly as ch 02 §3.4 gives it; the
        # project coordinator's `git status` reaches XO's read-only check.
        argv = argv_for(build("project_coordinator").spec)
        allowed = argv[argv.index("--allowedTools") + 1:argv.index("--disallowedTools")]
        self.assertEqual(sorted(allowed), sorted(["Read", "Grep", "Glob", "LS", "Bash(git log:*)",
                                                  "Bash(git show:*)", "Bash(ls:*)", "mcp__xo_comms__*"]))

    def test_a_coordinators_git_status_is_allowed_by_xos_read_only_check(self) -> None:
        root = Path("/projects/app")
        places = Places(session_folder=root, home=Path("/home/x"), state_root=Path("/home/x/.quirq"), worktree=None,
                        project_folder=root, worktrees_root=root / ".xo" / "worktrees", git_common_dir=None,
                        cli_homes=(), project_config_paths=())
        coordinator = SessionRef(id="cse_c", role="coordinator", cwd=root, project_pid="app")
        verdict = decide(Action(kind="command", tool="Bash", session=coordinator, command="git status",
                                raw={"command": "git status"}), PolicyContext(places=places, now="2026-10-19T00:00:00Z"))
        self.assertEqual(verdict.effect, "allow")

    def test_both_coordinators_compact_past_their_replace_point_and_a_thread_does_not(self) -> None:
        self.assertEqual({role: build(role).spec.replaced_when_full for role in (
            "workspace_coordinator", "project_coordinator", "thread")},
            {"workspace_coordinator": True, "project_coordinator": True, "thread": False})

    def test_workspace_and_project_coordinators_have_their_own_prompts(self) -> None:
        workspace, project = build("workspace_coordinator").spec, build("project_coordinator").spec
        self.assertIn("propose_project", workspace.system_prompt.text)
        self.assertIn("create_task", project.system_prompt.text)
        self.assertNotEqual(workspace.system_prompt.text, project.system_prompt.text)

    def test_a_result_that_comes_alone_is_the_coordinators_to_judge(self) -> None:
        """11-27: "act on a result without restating it" silenced every lone
        result; news is background only in the owner's turn, and whether to
        post stays the coordinator's call."""
        text = build("project_coordinator").spec.system_prompt.text
        self.assertNotIn("without restating it", text)
        for kept in ("When such news comes in with the owner's message, it follows that message as background: "
                     "answer the owner, and raise the news only where it changes what they must do.",
                     "Post only when the owner is waiting on it here and has not been told where it is"):
            self.assertIn(kept, text)

    def test_a_thread_keeps_every_tool_and_defaults_to_auto(self) -> None:
        for name in ("thread", "job"):
            with self.subTest(name):
                native = build(name, intelligence=READ).spec
                self.assertEqual((native.permissions.mode, native.tools, native.orchestration, native.effort),
                                 ("auto", c.ToolPolicy(preset="standard"), "none", "high"))
                self.assertEqual(native.mcp_servers, (COMMS,))
                self.assertEqual(build(name, NO_AUTO).spec.permissions.mode, "auto")

    def test_thread_mode_from_setting(self) -> None:
        for setting, mode in ((None, "auto"), ("auto", "auto"), ("skip", "bypass")):
            with self.subTest(setting=setting):
                self.assertEqual(thread_mode(setting), mode)
                self.assertEqual(build("thread", permissions=setting).spec.permissions.mode, mode)

    def test_coordinator_ignores_project_mode(self) -> None:
        self.assertEqual(build("project_coordinator", permissions="skip").spec.permissions.mode, "deny_unasked")

    def test_a_job_run_is_a_thread(self) -> None:
        self.assertEqual(build("job").spec, build("thread").spec)

    def test_plain_chat_takes_the_requests_mode_auto_by_default(self) -> None:
        plain = build("plain_chat", comms=None).spec
        self.assertEqual((plain.permissions.mode, plain.system_prompt, plain.mcp_servers, plain.effort),
                         ("auto", None, (composio.marker(),), None))
        for mode in ("ask", "accept_edits", "plan", "deny_unasked", "bypass"):
            with self.subTest(mode):
                self.assertEqual(build("plain_chat", request={"permission_mode": mode}).spec.permissions.mode, mode)
        with_comms = build("plain_chat", request={"comms": True}).spec
        self.assertEqual(with_comms.mcp_servers, (composio.marker(), COMMS))

    def test_plain_chat_mounts_composio_with_no_address_in_the_spec(self) -> None:
        """§0.108: the stored spec names Composio only; its URL (which holds
        the proxy token) is filled in when the process starts. Not comms: it
        is neither auto-approved nor ends a turn."""
        (server, *_rest) = build("plain_chat", comms=None).spec.mcp_servers
        self.assertEqual((server.name, server.transport, server.url, server.env, server.bearer_env,
                          server.auto_approve, server.terminal_tools),
                         ("composio", "http", None, {}, None, False, ()))

    def test_plain_chat_refuses_modes_the_runtime_lacks(self) -> None:
        narrow = dataclasses.replace(CLAUDE, features={**CLAUDE.features, "permissions.mode": c.FeatureSupport(
            support="native", values=("ask",))})
        for features, mode in ((narrow, "bypass"), (narrow, "auto"), (CLAUDE, "yolo")):
            with self.subTest(mode), self.assertRaises(PresetRefused) as caught:
                presets.build(ctx("plain_chat", request={"permission_mode": mode} if mode != "auto" else {}),
                              features)
            self.assertEqual(caught.exception.code, "unsupported_permission_mode")
            self.assertNotIn(mode, caught.exception.message.split("choose one of:")[1])

    def test_a_role_that_speaks_through_comms_needs_its_server(self) -> None:
        for name in ("workspace_coordinator", "project_coordinator", "thread", "job"):
            with self.subTest(name), self.assertRaises(PresetRefused):
                build(name, comms=None)
        with self.assertRaises(PresetRefused):
            build("plain_chat", comms=None, request={"comms": True})

    def test_preset_effort_follows_the_model(self) -> None:
        deepseek = Intelligence("deepseek", efforts=("high", "max"), default_effort=None)
        grok = Intelligence("grok-4.5", efforts=("low", "high"), default_effort="high")
        cases = ((deepseek, "medium", None), (grok, "xhigh", "high"), (grok, "low", "low"),
                 (Intelligence("grok-4.5"), "high", None), (dataclasses.replace(grok, effort="ultra"), "low", "ultra"),
                 (dataclasses.replace(grok, takes_effort=False), "low", None),
                 (Intelligence("unread", efforts=(), default_effort=None), "medium", "medium"))
        for intelligence, wanted, effort in cases:
            with self.subTest(model=intelligence.model, wanted=wanted):
                self.assertEqual(intended_effort(intelligence, wanted), effort)
        self.assertEqual(build("thread", intelligence=grok).spec.effort, "high")
        self.assertIsNone(build("thread").spec.effort)

    def test_pins_win_and_an_unread_catalog_leaves_effort_to_the_cli(self) -> None:
        pinned = build("thread", intelligence=Intelligence(model="haiku", effort="low")).spec
        self.assertEqual((pinned.model, pinned.effort), ("haiku", "low"))
        self.assertIsNone(build("workspace_coordinator").spec.effort)       # catalog unread: the CLI's own
        self.assertIsNone(build("thread").spec.effort)


    def test_an_unlisted_model_never_borrows_the_default_models_effort(self) -> None:
        from services.cowork_agent.storm.engine.catalog import Catalog
        catalog = Catalog.of("rt", [c.ModelInfo(id="d", is_default=True, default_effort="high",
                                                effort_options=c.EffortOption.plain("low", "high"))])
        self.assertEqual(Intelligence(model="gone").informed(catalog).default_effort, None)
        self.assertEqual(Intelligence().informed(catalog).default_effort, "high")


class PluggableTests(unittest.TestCase):
    def test_no_preset_branches_on_the_agent(self) -> None:
        for name in presets.PRESETS:
            with self.subTest(name):
                specs = [build(name, agent=m.name) for m in all_agents()]
                self.assertTrue(all(r == specs[0] for r in specs))

    def test_presets_keep_approval_checks_in_non_bypass_modes(self) -> None:
        self.assertEqual(sorted(ARGV), runtime_providers(), "a runtime without its argv builder here")
        modes = [m for m in CLAUDE.features["permissions.mode"].values if m != "bypass"]
        for runtime, (argv_of, bypassed) in ARGV.items():
            cases = [(name, {}) for name in presets.PRESETS] + \
                    [("plain_chat", {"permission_mode": m, "comms": comms}) for m in modes for comms in (False, True)]
            for name, request in cases:
                with self.subTest(runtime=runtime, preset=name, **request):
                    spec = build(name, request=request).spec
                    argv = argv_of(spec)
                    self.assertFalse([a for a in argv if any(flag in a for flag in (*SKIP_FLAGS, *CODEX_SKIP_FLAGS,
                                                                                    *AGY_SKIP_FLAGS, *ACP_SKIP_FLAGS))],
                                     argv)
                    self.assertFalse(bypassed(argv), argv)
                    if runtime == "codex" and spec.permissions.mode == "auto":
                        params = json.loads(argv[-1])
                        self.assertEqual((params["approvalPolicy"], params["sandbox"], params["approvalsReviewer"]),
                                         ("on-request", "workspace-write", "auto_review"))

    def test_the_thread_prompt_and_the_gate_name_the_same_owner_answers(self) -> None:
        from services.cowork_agent.storm.chats import lifecycle
        text = resources.files("services.cowork_agent.storm.presets").joinpath("prompts/thread.md").read_text(
            encoding="utf-8")
        self.assertIn("that includes a reply, or no_reply_needed when nothing is owed", text)
        self.assertLessEqual({"reply", "no_reply_needed"}, set(lifecycle.OWNER_ANSWERS))
        self.assertTrue(all(name in lifecycle.OWED_TEXT for name in ("reply", "no_reply_needed")))
        self.assertIn("you are the thread it asked for", text)

    def test_the_prompts_name_no_cli_and_no_cli_tool(self) -> None:
        agents = [m.name for m in all_agents()]
        qualified = re.compile(r"mcp__|xo_comms\.|call_mcp_tool|view_file|spawn_agent|\b(Bash|Grep|Glob|WebFetch|TodoWrite)\b")
        for path in resources.files("services.cowork_agent.storm.presets").joinpath("prompts").iterdir():
            text = path.read_text(encoding="utf-8")
            with self.subTest(path.name):
                self.assertFalse([a for a in agents if a.lower() in text.lower()])
                self.assertIsNone(qualified.search(text))


class FingerprintTests(unittest.TestCase):
    def test_it_moves_with_the_role_and_not_with_the_folder_pins_or_token(self) -> None:
        base = build("project_coordinator")
        same = build("project_coordinator", cwd="/elsewhere", intelligence=Intelligence(model="haiku", effort="high"),
                     comms=dataclasses.replace(COMMS, url="http://127.0.0.1:9/mcp", env={"XO_COMMS_TOKEN": "t"}))
        self.assertEqual(base.fingerprint, same.fingerprint)
        self.assertEqual(base.fingerprint, presets.fingerprint(base.spec))       # a stored spec compares
        self.assertNotEqual(base.fingerprint, build("workspace_coordinator").fingerprint)
        reworded = dataclasses.replace(base.spec, system_prompt=c.SystemPrompt(text="changed"))
        self.assertNotEqual(base.fingerprint, presets.fingerprint(reworded))
        retooled = dataclasses.replace(COMMS, terminal_tools=("reply",))
        self.assertNotEqual(base.fingerprint, build("project_coordinator", comms=retooled).fingerprint)


if __name__ == "__main__":
    unittest.main()


@dataclasses.dataclass(frozen=True)
class _Persona:
    """What a preset reads of ``storm.personas.Persona``."""

    name: str = "reviewer"
    level: str = "project"
    version: str = "sha256:abc"
    body: str = "Review the diff. Never change files."
    tools: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()


#: Each runtime's real feature list and check (the try shape and a
#: narrowing agent, checked on every runtime without a model call).
RUNTIMES = {name: load_capability("runtime", agent=name).runtime()
            for name in ("claude_code", "codex", "antigravity", "grok_build")}


class TryAndPersonaTests(unittest.TestCase):
    def test_a_try_is_a_thread_with_the_coordinators_read_only_shape(self) -> None:
        spec, thread = build("try").spec, build("thread").spec
        coordinator = build("project_coordinator").spec
        self.assertEqual((spec.tools, spec.permissions, spec.orchestration),
                         (coordinator.tools, coordinator.permissions, coordinator.orchestration))
        self.assertEqual((spec.system_prompt, spec.mcp_servers, spec.effort),
                         (thread.system_prompt, thread.mcp_servers, thread.effort))

    def test_every_runtime_enforces_a_try_or_refuses_it(self) -> None:
        for name, runtime in RUNTIMES.items():
            with self.subTest(name):
                result = presets.build(ctx("try", agent=name), runtime.features())
                report = _admit(runtime, result.spec, result.requires, name)
                for feature in ("tools.deny", "permissions.mode", "orchestration"):
                    self.assertIn(report.weakest(feature).enforced_by, ("cli", "host", "hook"), feature)

    def test_an_agents_instructions_follow_the_role_prompt(self) -> None:
        role = build("thread").spec.system_prompt
        prompt = build("thread", persona=_Persona()).spec.system_prompt
        self.assertEqual(prompt.mode, "append")
        self.assertTrue(prompt.text.startswith(role.text))
        self.assertTrue(prompt.text.endswith("# You work as the agent “reviewer”\n\nReview the diff. Never change "
                                             "files."))
        self.assertEqual(build("thread", persona=_Persona(body="  ")).spec.system_prompt, role)

    def test_an_agents_tools_narrow_only_where_xo_reviews(self) -> None:
        narrowing = _Persona(tools=("read", "search", "edit"), disallowed_tools=("web_fetch", "delete"))
        for setting in (None, "auto", "skip"):      # Auto and Skip: the CLI's own permissions decide
            with self.subTest(setting=setting):
                self.assertEqual(build("thread", permissions=setting, persona=narrowing).spec.tools,
                                 build("thread", permissions=setting).spec.tools)
        # A try keeps its own deny set and adds the agent's; nothing widens it.
        tried = build("try", persona=_Persona(tools=("read", "edit"), disallowed_tools=("delete",))).spec.tools
        self.assertEqual(tried.allow, build("try").spec.tools.allow)
        self.assertEqual(tried.deny, (*build("try").spec.tools.deny, "shell"))     # already denied: listed once

    def test_a_narrowed_agent_runs_on_every_runtime_in_auto(self) -> None:
        reader = _Persona(tools=("read", "search", "list"))
        for name, runtime in RUNTIMES.items():
            with self.subTest(name):
                runtime.check(presets.build(ctx("thread", agent=name, persona=reader), runtime.features()).spec)
