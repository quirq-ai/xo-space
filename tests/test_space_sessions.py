from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from routers import space
from scripts import list_runtime_mounts
from services.cowork_agent.adapters.claude_code import session_prompts
from services.cowork_agent.adapters.loader import list_capability_providers
from services.cowork_agent.visualizer import session_telemetry


ROOT = Path(__file__).resolve().parents[1]


class SpaceSessionsUiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is required for the date helper")
    def test_ranges_include_exactly_n_utc_dates(self) -> None:
        source = (ROOT / "space_ui/js/views/sessions.js").read_text()
        declarations = "\n".join(line for line in source.splitlines()
                                 if line.startswith(("const WDAYS=", "const cutoff=")))
        script = declarations + """
let win;
WDAYS['90d']=90;
const rows=[];
for(const now of ['2026-03-01','2026-12-03','2027-01-01']){
  Date.now=()=>Date.parse(now+'T00:00:00Z');
  for(win of ['today','7d','30d','90d','all'])rows.push([now,win,cutoff()]);
}
console.log(JSON.stringify(rows));
"""
        result = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
        days = {"today": 1, "7d": 7, "30d": 30, "90d": 90}
        for today, window, first in json.loads(result.stdout):
            with self.subTest(today=today, window=window):
                expected = (date.fromisoformat(today) - timedelta(days=days[window] - 1)).isoformat() if window in days else ""
                self.assertEqual(first, expected)

    def test_ui_exposes_current_session_features(self) -> None:
        view = (
            ROOT / "space_ui" / "js" / "views" / "sessions.js"
        ).read_text(encoding="utf-8")
        css = (
            ROOT / "space_ui" / "css" / "sessions.css"
        ).read_text(encoding="utf-8")
        app = (ROOT / "space_ui" / "js" / "app.js").read_text(encoding="utf-8")
        index = (ROOT / "space_ui" / "index.html").read_text(encoding="utf-8")

        self.assertIn("sess-sources", view)
        self.assertIn("const PAGE_SIZE=10", view)
        self.assertIn("Prompts by turn", view)
        self.assertIn("data/session_prompts.json?agent=", view)
        self.assertIn("unclassified", view)
        self.assertIn("cost is unavailable", view)
        self.assertIn(".sess-pager", css)
        self.assertIn(".sess-prompt", css)
        self.assertIn("sessions.js?v=", app)
        self.assertRegex(index, r"sessions\.css\?v=\d{8}-[a-z0-9]+")

    def test_the_usage_service_serves_the_runtimes_and_cursor_keeps_its_own(self) -> None:
        from services import telemetry
        served = {r.name for r in telemetry.runtimes() if r.served}
        self.assertTrue({"claude_code", "codex", "grok_build", "antigravity"} <= served)
        self.assertEqual(list_capability_providers("session_telemetry"), ["cursor"])

    def test_docker_mount_discovery_marks_telemetry_homes_optional(self) -> None:
        root = Path("/runtime-home")
        provider = SimpleNamespace(
            runtime_mounts=lambda: [root / ".native-sessions"]
        )
        with mock.patch.object(
            list_runtime_mounts.Path,
            "home",
            return_value=root,
        ), mock.patch.object(
            list_runtime_mounts,
            "all_agents",
            return_value=[],
        ), mock.patch.object(
            list_runtime_mounts,
            "list_capability_providers",
            return_value=["telemetry"],
        ), mock.patch.object(
            list_runtime_mounts,
            "try_load_capability",
            return_value=provider,
        ):
            mounts = list_runtime_mounts.runtime_mounts()

        self.assertEqual(
            mounts,
            [(".native-sessions", "/runtime-home/.native-sessions", False)],
        )


class CombinedSessionsTests(unittest.TestCase):
    def setUp(self) -> None:
        # Only the stub providers below: none of the usage service's runtimes.
        patcher = mock.patch.object(session_telemetry.telemetry, "sessions", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _good_payload() -> dict:
        return {
            "source": {
                "id": "good",
                "label": "Good",
                "cost_status": "estimated",
            },
            "meta_priority": 1,
            "meta": {"pricing_version": "v1"},
            "totals": {"sessions": 1, "tokens": 10, "cost_usd": 1.5},
            "project_keys": ["/work/a"],
            "sessions": [
                {
                    "id": "one",
                    "key": "good:one",
                    "agent": "good",
                    "started_at": "2026-01-01T00:00:00Z",
                }
            ],
            "daily_models": [],
            "daily_sessions": [],
            "daily_tools": [],
        }

    def test_one_bad_provider_does_not_hide_healthy_data(self) -> None:
        good = SimpleNamespace(
            SOURCE_ID="good",
            SOURCE_LABEL="Good",
            COST_STATUS="estimated",
            collect_session_telemetry=self._good_payload,
        )
        bad = SimpleNamespace(
            SOURCE_ID="bad",
            SOURCE_LABEL="Bad",
            COST_STATUS="unavailable",
            collect_session_telemetry=mock.Mock(
                side_effect=RuntimeError("not ready")
            ),
        )

        def load(_capability: str, *, agent: str):
            return {"bad": bad, "good": good}[agent]

        with mock.patch.object(
            session_telemetry,
            "list_capability_providers",
            return_value=["bad", "good"],
        ), mock.patch.object(
            session_telemetry,
            "try_load_capability",
            side_effect=load,
        ):
            data = session_telemetry.build_session_telemetry()

        self.assertEqual(data["totals"]["sessions"], 1)
        self.assertEqual(data["sessions"][0]["key"], "good:one")
        statuses = {
            row["id"]: row["status"] for row in data["meta"]["sources"]
        }
        self.assertEqual(statuses, {"bad": "unavailable", "good": "available"})

    def test_unavailable_provider_is_logged_once_until_it_changes(self) -> None:
        # The watcher rebuilds this view every tick; a runtime that is simply
        # not installed must not repeat the same warning on every rebuild.
        good = SimpleNamespace(
            SOURCE_ID="good",
            SOURCE_LABEL="Good",
            COST_STATUS="estimated",
            collect_session_telemetry=self._good_payload,
        )
        flaky = SimpleNamespace(
            SOURCE_ID="flaky",
            SOURCE_LABEL="Flaky",
            COST_STATUS="unavailable",
            collect_session_telemetry=mock.Mock(
                side_effect=[
                    RuntimeError("state DB not found"),
                    RuntimeError("state DB not found"),
                    RuntimeError("permission denied"),
                    self._good_payload(),
                ]
            ),
        )

        def load(_capability: str, *, agent: str):
            return {"flaky": flaky, "good": good}[agent]

        session_telemetry._unavailable_reasons.clear()
        self.addCleanup(session_telemetry._unavailable_reasons.clear)
        with mock.patch.object(
            session_telemetry,
            "list_capability_providers",
            return_value=["flaky", "good"],
        ), mock.patch.object(
            session_telemetry,
            "try_load_capability",
            side_effect=load,
        ), mock.patch("builtins.print") as fake_print:
            for _ in range(4):
                session_telemetry.build_session_telemetry()

        lines = [str(call.args[0]) for call in fake_print.call_args_list]
        self.assertEqual(
            [line.split(" — ")[0] for line in lines],
            [
                "⚠️ session telemetry provider flaky unavailable (state DB not found)",
                "⚠️ session telemetry provider flaky unavailable (permission denied)",
                "✅ session telemetry provider flaky available again",
            ],
        )


class SessionPromptTests(unittest.IsolatedAsyncioTestCase):
    def test_claude_prompts_are_lazy_clean_and_grouped_by_exchange(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects"
            transcript = projects / "encoded-project" / "session-1.jsonl"
            transcript.parent.mkdir(parents=True)
            rows = [
                {
                    "type": "user",
                    "timestamp": "2026-07-25T01:00:00Z",
                    "message": {
                        "content": "Plan this "
                        "<system-reminder>DO_NOT_LEAK</system-reminder>"
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "reply"},
                            {"type": "tool_use", "name": "Read"},
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "content": "ignored"}]
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-07-25T01:01:00Z",
                    "message": {
                        "content": "<command-name>/review</command-name>"
                        "<command-args>src</command-args>"
                    },
                },
            ]
            transcript.write_text(
                "".join(json.dumps(row) + "\n" for row in rows),
                encoding="utf-8",
            )

            with mock.patch.dict(
                os.environ,
                {"CLAUDE_PROJECTS_DIR": str(projects)},
            ):
                data = session_prompts.collect_session_prompts("session-1")

        self.assertEqual(data["total_prompts"], 2)
        self.assertEqual(data["prompts"][0]["text"], "Plan this")
        self.assertEqual(data["prompts"][0]["responses"], 1)
        self.assertEqual(data["prompts"][0]["tool_uses"], 1)
        self.assertEqual(data["prompts"][1]["text"], "/review src")
        self.assertNotIn("DO_NOT_LEAK", json.dumps(data))

    async def test_prompt_endpoint_degrades_for_unsupported_source(self) -> None:
        space._session_prompts_cache.clear()
        response = await space.session_prompts_data("hermes", "session-1")
        body = json.loads(response.body)
        self.assertFalse(body["supported"])
        self.assertEqual(body["prompts"], [])


if __name__ == "__main__":
    unittest.main()
