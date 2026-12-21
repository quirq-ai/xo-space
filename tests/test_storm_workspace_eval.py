"""The workspace router on 20 labelled owner messages, before and after
12-21 ("the workspace coordinator answers; only work goes to a project").

No model runs: the decision model is mocked. "Before" plays the old
question (tag every project the message asks to change *or asks about*) as
a model that tags each project a message names; "after" plays the new one
(is it work? then which projects) as a model that answers as labelled. So
this checks what the router does with the answers, and that the questions
it asks are the new ones, not how well a real model answers them.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import services.decision_models as dm
from services.cowork_agent.storm.chats import router

FIXTURE = Path(__file__).parent / "fixtures" / "storm" / "workspace_messages.json"
THRESHOLD = 0.6


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _named(text: str, projects: dict[str, str]) -> list[str]:
    return [p for p in projects if re.search(rf"\b{re.escape(p)}\b", text, re.I)
            or (p == "site" and re.search(r"\bwebsite\b", text, re.I))]


def _before(text: str, projects: dict[str, str]) -> list[str]:
    """The old route: every project the message was about was forwarded."""
    named = _named(text, projects)
    answer = dm.Answer(router.PROJECTS_ID, "tags", probabilities={p: 0.9 for p in projects},
                       applies={p: p in named for p in projects})
    route = router.decide("workspace", dm.Result("mock", {router.ASKS_ID: dm.Answer(
        router.ASKS_ID, "choice", "work", 0.9), router.PROJECTS_ID: answer}), THRESHOLD, catalog=None)
    return [a["project"] for a in route["actions"]]


def _after(message: dict, projects: dict[str, str]) -> list[str]:
    asks = dm.Answer(router.ASKS_ID, "choice", message["asks"], 0.9)
    tags = dm.Answer(router.PROJECTS_ID, "tags", probabilities={p: 0.9 for p in projects},
                     applies={p: p in message["projects"] for p in projects})
    route = router.decide("workspace", dm.Result("mock", {router.ASKS_ID: asks, router.PROJECTS_ID: tags}),
                          THRESHOLD, catalog=None)
    return [a["project"] for a in route["actions"]]


class WorkspaceEvalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = _load()
        self.projects = self.data["projects"]
        self.messages = self.data["messages"]

    def test_the_fixture_is_twenty_labelled_messages(self) -> None:
        self.assertEqual(len(self.messages), 20)
        for m in self.messages:
            self.assertIn(m["asks"], router.WORKSPACE_ASKS)
            self.assertEqual(bool(m["projects"]), m["asks"] == "work", m["text"])

    def test_the_router_asks_whether_it_is_work(self) -> None:
        asks, tags = router.workspace_questions(self.projects)
        self.assertEqual(set(asks.options), set(router.WORKSPACE_ASKS))
        self.assertEqual(set(tags.tags), set(self.projects))

    def test_before_and_after(self) -> None:
        before = {m["text"]: _before(m["text"], self.projects) for m in self.messages}
        after = {m["text"]: _after(m, self.projects) for m in self.messages}
        questions = [m for m in self.messages if m["asks"] != "work"]
        work = [m for m in self.messages if m["asks"] == "work"]
        # Before: a question that names a project was forwarded to it.
        self.assertGreaterEqual(sum(bool(before[m["text"]]) for m in questions), 4)
        # After: no question or remark is forwarded, and every piece of work reaches exactly its projects.
        self.assertEqual([m["text"] for m in questions if after[m["text"]]], [])
        for m in work:
            with self.subTest(m["text"]):
                self.assertEqual(sorted(after[m["text"]]), sorted(m["projects"]))


if __name__ == "__main__":
    unittest.main()
