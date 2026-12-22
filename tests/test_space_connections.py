"""The Inbox and Connectors views name no agent: agent-specific code lives only
under an adapter's own folders (AGENTS.md, "Agent-modular architecture")."""
from __future__ import annotations

import unittest
from pathlib import Path

from services.cowork_agent.registry.adapter_registry import list_adapters

UI = Path(__file__).resolve().parents[1] / "space_ui"
AGENTS = tuple(list_adapters())   # every agent the registry discovers, never a hand-kept list


class AgentNeutralViewsTests(unittest.TestCase):
    def test_no_agent_literal_in_the_two_views(self) -> None:
        for rel in ("js/views/inbox.js", "js/views/connectors.js"):
            src = (UI / rel).read_text(encoding="utf-8")
            for agent in AGENTS:
                self.assertNotIn(agent, src, rel)


if __name__ == "__main__":
    unittest.main()
