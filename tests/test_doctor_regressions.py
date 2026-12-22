"""#188: the user's own broken Space (2026-09-23) reads as intended end to end.
Each item of the issue is pinned by its own test in the doctor test modules."""

from __future__ import annotations

import json
import shutil
import unittest

from tests.doctor_sandbox import PID, DoctorSandbox

OTHER = "11111111-1111-4111-8111-111111111111"


class TheUsersBrokenSpaceTests(DoctorSandbox):
    """2026-09-23: offsets.json and a todos.json emptied, a stats.json corrupted,
    the Space timeline emptied, then that project's folder deleted."""

    def test_it_reads_as_intended(self) -> None:
        brain = self.projects / "brain" / ".xo"
        shutil.copytree(self.projects / "sample-project" / ".xo", brain)
        identity = json.loads((brain / "project.json").read_text(encoding="utf-8"))
        (brain / "project.json").write_text(json.dumps({**identity, "pid": OTHER, "name": "brain"}), encoding="utf-8")
        (brain / "todos.json").write_text("", encoding="utf-8")
        (self.state / "projects" / "offsets.json").write_text("", encoding="utf-8")
        stats = self.state / "projects" / PID / "sessions" / "sessions-augment.json"
        stats.write_text(stats.read_text(encoding="utf-8").replace(",", "", 1), encoding="utf-8")
        (self.state / "projects" / "timeline.jsonl").write_text("", encoding="utf-8")
        shutil.rmtree(self.projects / "sample-project")

        problems = self.problems()
        ids = {f["id"] for f in problems}
        self.assertTrue({"read.empty", "history.empty", "runtime.leftover"} <= ids, ids)
        for finding in problems:
            with self.subTest(finding=finding["key"]):
                self.assertTrue(finding.get("title"), finding)
                self.assertTrue(finding.get("next_step"), finding)
                self.assertNotIn("exists nowhere else", finding["why_it_matters"])
        consequences = [f["consequence"] for f in problems if f.get("consequence")]
        self.assertEqual(len(consequences), len(set(consequences)), consequences)
        [leftover] = [f for f in problems if f["id"] == "runtime.leftover"]
        self.assertEqual(leftover["details"]["project_name"], "sample-project")
        self.assertIn("sessions-augment.json", " ".join(e["value"] for e in leftover["evidence"]))
        self.assertNotIn(f"projects/{PID}/sessions/sessions-augment.json", [f["subject"] for f in problems])
