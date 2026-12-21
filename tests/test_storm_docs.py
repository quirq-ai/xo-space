"""Pins the engineering guides against live storm, doctor and projects-root facts.

The weekly docs pass keeps DEVELOPING.md / README / INSTALLATION in step with
the capability loader, doctor CHECKS, OpenClaw stop, founder control, and
skills sources. When a pin fails, update the guide to the code, not the
other way around.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from services.cowork_agent.adapters.loader import list_capability_providers
from services.cowork_agent.project_layout import xo_projects_root
from services.cowork_agent.skill_sources import MAX_DEPTH, MAX_REPO_BYTES, PREVIEW_TTL_S
from services.cowork_agent.storm.engine.admission import PAID_THRESHOLD
from services.cowork_agent.storm.presets.common import SETTING_TO_MODE
from services.cowork_agent.storm.store import SCHEMA_VERSION
from services.cowork_agent.storm.store.migrations import STEPS
from services.doctor.run import CHECKS


ROOT = Path(__file__).resolve().parents[1]
DASHES = re.compile("[\u2013\u2014]")
#: Same ids as inbox/connections docs tests. Do not use these lowercase
#: spellings after DEVELOPING.md section 10.8: those tests slice to EOF.
AGENT_NAMES = ("openclaw", "hermes", "claude_code", "codex", "antigravity",
               "grokbot", "grok_build", "opencode")


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


class StormDocsTests(unittest.TestCase):
    def test_runtime_capability_matches_the_capability_table(self) -> None:
        providers = list_capability_providers("runtime")
        self.assertEqual(providers, ["antigravity", "claude_code", "codex", "grok_build", "opencode"])
        table = read("DEVELOPING.md")
        table = table[table.index("| `runtime` |"): table.index("\n", table.index("| `runtime` |"))]
        # openclaw, claude_code, codex, hermes, antigravity, grokbot, grok_build, opencode
        cells = [c.strip() for c in table.split("|")[3:11]]
        self.assertEqual(cells, ["no", "✓", "✓", "no", "✓", "no", "✓", "✓"])
        self.assertNotIn("until their runtimes", read("DEVELOPING.md"))
        self.assertNotIn("C1 and C2", read("DEVELOPING.md"))
        self.assertNotIn("`cursor`", read("DEVELOPING.md")[read("DEVELOPING.md").index("| `runtime` |"):
                                                          read("DEVELOPING.md").index("| `runtime` |") + 200])

    def test_usage_capability_is_a_module_or_package(self) -> None:
        providers = list_capability_providers("usage")
        self.assertEqual(
            providers,
            ["antigravity", "claude_code", "codex", "grok_build", "hermes", "openclaw", "opencode"],
        )
        usage_row = read("DEVELOPING.md")
        usage_row = usage_row[usage_row.index("| `usage` |"): usage_row.index("\n", usage_row.index("| `usage` |"))]
        self.assertIn("package", usage_row)
        self.assertIn("`usage/__init__.py`", read("DEVELOPING.md"))

    def test_readme_names_storm_agents_and_does_not_retire_codex_exec(self) -> None:
        readme = read("README.md")
        self.assertIn("`codex app-server`", readme)
        self.assertIn("`codex exec`", readme)
        self.assertIn("Claude Code, Codex, Antigravity, Grok Build or OpenCode", readme)
        self.assertIn("`grok_build`", readme)
        self.assertIn("`opencode`", readme)
        self.assertNotIn("`cursor`", readme)
        self.assertIn("/api/chat/sessions/", readme)
        self.assertIn("`{stream_id}`", readme)
        self.assertIn("does not follow a storm session", squash(readme))
        self.assertIn("/api/chat/intent", readme)
        self.assertIn("/api/remote-control/*", readme)
        self.assertIn("/api/skills/sources/preview", readme)

    def test_chat_view_still_speaks_todays_stream_id_contract(self) -> None:
        chat = read("space_ui/js/views/chat.js")
        self.assertIn("stream_id", chat)
        self.assertIn("/api/chat/stream/{id}", chat)
        ui = read("space_ui/README.md")
        self.assertIn("does not follow a storm session", ui)
        self.assertIn("GET /api/chat/stream/{stream_id}", ui)
        self.assertIn("no Remote Control button", ui)
        self.assertIn("no paid/Stop/pause controls", ui)

    def test_projects_root_unset_is_home(self) -> None:
        src = ast.parse((ROOT / "services/cowork_agent/project_layout.py").read_text(encoding="utf-8"))
        fallback = None
        for node in src.body:
            if isinstance(node, ast.FunctionDef) and node.name == "xo_projects_root":
                for child in ast.walk(node):
                    if isinstance(child, ast.Constant) and child.value == "~":
                        fallback = child.value
        self.assertEqual(fallback, "~")
        self.assertTrue(callable(xo_projects_root))
        for rel in ("DEVELOPING.md", "INSTALLATION.md", "README.md", ".env.example"):
            text = read(rel)
            self.assertIn("~", text)
            self.assertIn("XO_PROJECTS_ROOT", text)

    def test_doctor_checks_and_move_aside_are_documented(self) -> None:
        names = [name for name, _ in CHECKS]
        self.assertEqual(
            names,
            [
                "roots", "disk", "read", "content", "history", "perms", "space",
                "projects", "runtime", "tmp", "layout", "legacy", "watcher",
                "components", "connections", "github", "scheduler", "usage",
                "relay", "growth",
            ],
        )
        dev = read("DEVELOPING.md")
        section = dev[dev.index("## 15. xo-doctor"):]
        for name in names:
            self.assertIn(f"`{name}`", section)
        self.assertIn("GET /api/doctor", section)
        self.assertIn("doctor_identity_lost", section)
        self.assertIn("/api/doctor/runtime-leftovers/{key}/move-aside", section)
        install = read("INSTALLATION.md")
        self.assertIn("## Health checks", install)
        self.assertIn("GET /api/doctor", install)
        self.assertIn("doctor_identity_lost", install)

    def test_openclaw_stop_default_is_ninety_seconds(self) -> None:
        header = read("config/agents/openclaw/agent.sh").splitlines()[:12]
        joined = "\n".join(header)
        self.assertIn("default 90", joined)
        self.assertIn("/gateway/restart's 30 s timeout", joined)
        install = read("INSTALLATION.md")
        self.assertIn("agent.sh stop", install)
        self.assertIn("90 s", install)
        self.assertIn("30 s", install)
        self.assertIn("Hermes", install)
        dev = squash(read("DEVELOPING.md"))
        self.assertIn("agent.sh stop", dev)
        self.assertIn("default 90 s", dev)

    def test_founder_paid_and_advisory_are_documented(self) -> None:
        self.assertEqual(PAID_THRESHOLD, 1.0)
        self.assertEqual(SCHEMA_VERSION, 13)
        dev = read("DEVELOPING.md")
        section = squash(dev[dev.index("## 14. Founder control"): dev.index("## 15. xo-doctor")])
        self.assertIn("POST /api/chat/intent/stop", section)
        self.assertIn("PAID_THRESHOLD", section)
        self.assertIn("1.0", section)
        self.assertIn("`never`", section)
        self.assertIn("`ask`", section)
        self.assertIn("`always`", section)
        self.assertIn("GET /api/advisory", section)
        self.assertIn("this build is 13", squash(dev))
        self.assertIn("/api/chat/runtime-policy", dev)
        self.assertIn("threads/{ts}/continue", dev)
        self.assertIn("Space UI has no Stop", section)
        self.assertIsNone(DASHES.search(section))

    def test_schema_permissions_effort_and_workspace_requests(self) -> None:
        self.assertIn("workspace_requests", STEPS[11])
        self.assertIn("'auto', 'auto_xo', 'skip'", STEPS[10])
        self.assertIn("length(effort) BETWEEN 1 AND 32", STEPS[12])
        self.assertIn("permissions IN ('auto', 'skip')", STEPS[13])
        self.assertEqual(SETTING_TO_MODE, {"auto": "auto", "skip": "bypass"})
        self.assertEqual(len(SETTING_TO_MODE), 2)
        dev = squash(read("DEVELOPING.md"))
        self.assertIn("workspace request", dev)
        self.assertIn("`SETTING_TO_MODE`", dev)
        self.assertIn("storm/chats/requests.py", dev)
        self.assertIn("EFFORT_ID_PATTERN", dev)
        self.assertIn("reply-gate", dev)
        self.assertIn("OWNER_ANSWERS", dev)

    def test_installer_trust_never_resets_an_untrusted_tree(self) -> None:
        install_sh = read("install.sh")
        self.assertIn("checkout_trust_problem()", install_sh)
        self.assertIn("Stop rather than fall back to a managed clone", install_sh)
        self.assertIn('git -C "$REPO_DIR" reset --hard', install_sh)
        guide = read("INSTALLATION.md")
        self.assertIn("## Installer trust", guide)
        self.assertIn("never `git reset`s an untrusted tree", guide)

    def test_remote_control_is_documented_as_adapter_owned(self) -> None:
        developing = read("DEVELOPING.md")
        section = squash(developing[developing.index("## 16. Remote Control"):])
        self.assertIn("GET /api/remote-control/status", section)
        self.assertIn("POST /api/remote-control/pair", section)
        self.assertIn("XO_RC_DIR", section)
        self.assertIn("RESPONSE_WAIT_SECONDS", section)
        self.assertIn("~/.claude/.credentials.json", section)
        self.assertIn("/api/remote-control/*", read("README.md"))
        self.assertIn("## Remote Control", read("INSTALLATION.md"))
        ui = read("space_ui/README.md")
        self.assertIn("no Remote Control button", ui)
        self.assertIn("no paid/Stop/pause controls", ui)

    def test_acp_runtimes_and_github_pulls_are_documented(self) -> None:
        dev = read("DEVELOPING.md")
        self.assertIn("services/cowork_agent/acp/", dev)
        self.assertIn("runtime_lifecycle/", dev)
        self.assertIn("/api/xo-projects/{id}/github/pulls", dev)
        self.assertIn("git merge-tree", dev)
        self.assertIn("/api/coworker/updates/", dev)
        ui = read("space_ui/README.md")
        self.assertIn("/api/xo-projects/{id}/download", ui)
        self.assertIn("does not call it", ui)

    def test_openclaw_cli_config_and_agy_installer_are_documented(self) -> None:
        install = read("INSTALLATION.md")
        self.assertIn("openclaw config set --batch-json", install)
        self.assertIn("OPENCLAW_VERSION", install)
        self.assertIn("2026.12.2", install)
        self.assertIn("antigravity.google/cli/install.sh", install)
        self.assertIn("## Antigravity CLI", install)

    def test_skills_inventory_and_github_sources_are_documented(self) -> None:
        self.assertEqual(PREVIEW_TTL_S, 15 * 60)
        self.assertEqual(MAX_REPO_BYTES, 50 * 1024 * 1024)
        self.assertEqual(MAX_DEPTH, 3)
        self.assertEqual(
            list_capability_providers("skill_roots"),
            ["antigravity", "claude_code", "codex", "grok_build", "opencode"],
        )
        dev = read("DEVELOPING.md")
        section = squash(dev[dev.index("## 19. Skills"):])
        for route in (
            "GET /api/xo-projects/{id}/skills",
            "GET /api/skills/catalog",
            "POST /api/skills/sources/preview",
            "POST /api/skills/install",
        ):
            self.assertIn(route, section)
        self.assertIn("15 minutes", section)
        self.assertIn("50 MB", section)
        self.assertIn("github.com", section)
        self.assertIn("Nothing from the repo runs", section)
        self.assertIn("skill_inventory", section)
        self.assertIn("<state>/skills/sources.json", section)
        install = read("INSTALLATION.md")
        self.assertIn("## Skills from GitHub", install)
        self.assertIn("POST /api/skills/sources/preview", install)
        self.assertIsNone(DASHES.search(section))

    def test_no_en_or_em_dashes_in_new_sections(self) -> None:
        dev = read("DEVELOPING.md")
        for heading in (
            "## 14. Founder control",
            "## 15. xo-doctor",
            "## 16. Remote Control",
            "## 17. Every runtime on every Space",
            "## 18. Usage telemetry",
            "## 19. Skills",
        ):
            start = dev.index(heading)
            nxt = dev.find("\n## ", start + 4)
            block = dev[start:] if nxt < 0 else dev[start:nxt]
            self.assertIsNone(DASHES.search(block), heading)

    def test_new_sections_do_not_use_lowercase_agent_ids(self) -> None:
        # inbox/connections tests slice from 10.8 / 11 to EOF; keep this belt too.
        dev = read("DEVELOPING.md")
        tail = dev[dev.index("## 14. Founder control"):]
        for agent in AGENT_NAMES:
            self.assertNotIn(agent, tail, agent)

    def test_gateway_sweep_skip_codes_match_the_code(self) -> None:
        from services.cowork_agent.connectors.composio import service
        src = Path(service.__file__).read_text(encoding="utf-8")
        self.assertIn('skipped="no_agents"', src)
        self.assertIn('skipped="no_key"', src)
        self.assertIn('skipped="account_unavailable"', src)
        comment = src[src.index("class GatewaySweep"): src.index("def ran")]
        self.assertIn('"no_agents"', comment)
        self.assertIn('"no_key"', comment)
        self.assertNotIn("no_credential", comment)


if __name__ == "__main__":
    unittest.main()
