"""OpenCode's agents capability: /api/agents with OpenCode as the Space agent."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from routers.cowork_agent.agents import CreateAgentBody, UpdateAgentBody
from services.cowork_agent.adapters.loader import try_load_capability


class OpencodeAgentsTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        patched = mock.patch.dict(os.environ, {"XO_PROJECTS_ROOT": root.name})
        patched.start()
        self.addCleanup(patched.stop)
        self.agents = try_load_capability("agents", agent="opencode")

    def test_an_agent_is_created_listed_read_and_renamed(self):
        self.assertIsNotNone(self.agents, "OpenCode has no agents capability")
        made = self.agents.create_agent(CreateAgentBody(name="Research", description="reads papers"))
        self.assertEqual((made["name"], made["metadata"]["backend"]), ("research", "opencode"))
        self.assertEqual([a["name"] for a in self.agents.list_agents()], ["research"])
        self.assertEqual(self.agents.get_detail("research")["description"], "reads papers")
        self.agents.patch("research", UpdateAgentBody(name="Reader"))
        self.assertEqual(self.agents.get_detail("research")["display_name"], "Reader")
        self.assertEqual(self.agents.create_agent(CreateAgentBody(name="Research")).status_code, 409)

    def test_another_runtimes_agent_is_listed_but_not_ours(self):
        # agent folders are shared across runtimes, as with the peers; only the owner reads or changes the record
        try_load_capability("agents", agent="codex").create_agent(CreateAgentBody(name="Elsewhere"))
        self.assertEqual([a["name"] for a in self.agents.list_agents()], ["elsewhere"])
        self.assertIsNone(self.agents.get_detail("elsewhere"))
        self.assertIsNone(self.agents.patch("elsewhere", UpdateAgentBody(name="Mine")))
