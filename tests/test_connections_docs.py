from __future__ import annotations

import re
import unittest
from pathlib import Path

from services.cowork_agent import quirq_catalog
from services.cowork_agent.registry.adapter_registry import list_adapters


ROOT = Path(__file__).resolve().parents[1]
DASHES = re.compile("[\\u2013\\u2014]")  # en dash, em dash: banned in new docs
AGENT_NAMES = tuple(list_adapters())   # every agent the registry discovers, never a hand-kept list


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def squash(text: str) -> str:
    """Collapse whitespace so a sentence wrapped across lines still pins."""
    return re.sub(r"\s+", " ", text)


def lines_with(text: str, needle: str) -> list[str]:
    found = [line for line in text.splitlines() if needle in line]
    assert found, f"no line contains {needle!r}"
    return found


class ConnectionsDocsTests(unittest.TestCase):
    """Keep local API/catalog references aligned with connection behavior.

    Detailed user guides live in xo-docs. The compact Wiki's navigation is
    covered separately by test_space_wiki.
    """

    # ------------------------------------------------------------- quirq catalog
    def test_quirq_catalog_describes_the_connections_tree(self) -> None:
        d = quirq_catalog._description
        self.assertEqual(
            d("connections", is_dir=True),
            "Per-connection polling: config, state, and collected events, one folder per toolkit",
        )
        self.assertEqual(
            d("connections/gmail", is_dir=True),
            "Polled connection: what to collect, how often, and what arrived",
        )
        self.assertEqual(
            d("connections/gmail/config.json", is_dir=False),
            "What to collect and how often; hand-editable",
        )
        self.assertEqual(
            d("connections/gmail/state.json", is_dir=False),
            "Poll cursors and the last result",
        )
        for name in ("events.jsonl", "events.20260911T120000Z.jsonl"):
            self.assertEqual(
                d(f"connections/gmail/{name}", is_dir=False),
                "Collected items, append-only, rotated at 2 MB",
            )
        # scoped: a deeper directory, a connection file the rules do not name,
        # and the same basenames elsewhere keep their own labels
        self.assertEqual(d("connections/gmail/deeper", is_dir=True), "Directory")
        self.assertEqual(d("connections/gmail/other.txt", is_dir=False), "Machine-local state file")
        self.assertEqual(d("state.json", is_dir=False), "Installation and onboarding state")
        self.assertEqual(
            d("projects/x/events.jsonl", is_dir=False),
            "Project history and runtime state, keyed by pid; never synced",
        )
        self.assertEqual(d("connectionsx", is_dir=True), "Directory")
        for rel, is_dir in (("connections", True), ("connections/gmail", True),
                            ("connections/gmail/config.json", False),
                            ("connections/gmail/state.json", False),
                            ("connections/gmail/events.jsonl", False)):
            self.assertIsNone(DASHES.search(d(rel, is_dir=is_dir)))

    # ------------------------------------------------------------- README
    def test_readme_documents_feeders_url_and_connections_polling(self) -> None:
        readme = read("space_ui/README.md")
        section = readme[readme.index("## Inbox tab"): readme.index("## Data format")]
        # the feeders and their cursors
        for name in ("| `issues` |", "| `connections` |", "`cursors.issues`", "`cursors.connections`"):
            self.assertIn(name, section)
        self.assertIn("### Connections polling", section)
        sub = section[section.index("### Connections polling"): section.index("### Hand-editing")]
        self.assertIn("~/.quirq/connections/<toolkit>/", sub)
        for name in ("config.json", "state.json", "events.jsonl"):
            self.assertIn(name, sub)
        for route in (
            "`GET /api/connections`",
            "`GET /api/connections/{toolkit}`",
            "`POST /api/connections/{toolkit}/poll`",
            "`GET /api/connections/{toolkit}/events?limit=1..500`",
        ):
            self.assertIn(route, sub)
        self.assertIn("404 `unknown_toolkit`", sub)
        for var in ("`XO_CONNECTIONS_POLL_ENABLED`", "`XO_CONNECTIONS_POLL_TICK_S`"):
            self.assertIn(var, sub)
        self.assertIsNone(DASHES.search(section))
        for agent in AGENT_NAMES:
            self.assertNotIn(agent, sub)

    def test_developing_guide_lists_the_package_and_explains_degradation(self) -> None:
        dev = read("DEVELOPING.md")
        layout = dev[dev.index("## 2. Repository layout"): dev.index("## 3. How dispatch works")]
        # top level under services/, beside inbox/ and swarm_api/, never under cowork_agent/
        start = layout.index("services/  ")
        services_block = layout[start:layout.index("  cowork_agent/  ", start)]
        self.assertIn("  connections/", services_block)
        self.assertNotIn("cowork_agent/connections", dev)
        for module in ("store", "collectors", "mcp_client", "poller", "service"):
            self.assertIn(module, layout)
            self.assertTrue((ROOT / "services" / "connections" / f"{module}.py").exists(), module)
        self.assertIn("bff/connections.py", layout)
        self.assertIn("### 10.8 Connections polling", dev)
        sub = dev[dev.index("### 10.8 Connections polling"):]
        self.assertIn("`~/.quirq/connections/<toolkit>/config.json`", sub)
        for var in ("`XO_CONNECTIONS_POLL_ENABLED=false`", "`XO_CONNECTIONS_POLL_TICK_S`"):
            self.assertIn(var, sub)
        self.assertIsNone(DASHES.search(sub))
        for agent in AGENT_NAMES:
            self.assertNotIn(agent, sub)

    def test_env_example_lists_the_two_variables_commented(self) -> None:
        env = read(".env.example")
        self.assertIn("# XO_CONNECTIONS_POLL_ENABLED=true", env)
        self.assertIn("# XO_CONNECTIONS_POLL_TICK_S=30", env)
        # never set for real in the example: the defaults are the documentation
        self.assertNotRegex(env, r"(?m)^XO_CONNECTIONS_POLL_")


class DocsMatchTheCodeTests(unittest.TestCase):
    """What the docs name (toolkits, collectors, modules, constants, exported
    functions) exists in the code. Wording is not pinned: a reworded sentence
    is not a bug."""

    @staticmethod
    def _catalog() -> dict[str, list[str]]:
        from services.connections import collectors
        from services.cowork_agent.connectors.composio.service import TOOLKITS
        return {t: [s["id"] for s in collectors.catalog(t)] for t in TOOLKITS if collectors.catalog(t)}

    def test_every_collector_is_listed_where_the_catalog_is_described(self) -> None:
        cat = self._catalog()
        self.assertEqual(set(cat), {"gmail", "googlecalendar", "notion", "slack", "telegram"})
        # DEVELOPING 10.8: the catalog sentence names every toolkit and collector id
        dev = squash(read("DEVELOPING.md"))
        sentence = dev[dev.index("the read-only catalog:"): dev.index("every other toolkit has an empty list")]
        for toolkit, ids in cat.items():
            self.assertIn(f"`{toolkit}`", sentence)
            for cid in ids:
                self.assertIn(f"`{cid}`", sentence)
        # .env.example: the polling block lists them as "toolkit: id, id"
        env = read(".env.example")
        block = squash(env[env.index("# Connections polling (Inbox)"): env.index("# XO_CONNECTIONS_POLL_ENABLED")])
        for toolkit, ids in cat.items():
            self.assertIn(f"{toolkit}: {', '.join(ids)}", block)
        self.assertIn("(one MCP session per poll)", block)
        # README: the tree comment lists the toolkits, the prose every collector
        readme = read("space_ui/README.md")
        tree = [line for line in readme.splitlines() if line.startswith("~/.quirq/connections/<toolkit>/")]
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0].split("#", 1)[1].strip(), ", ".join(cat))
        prose = squash(readme[readme.index("Collectors are read-only tools from the catalog"):
                              readme.index("Routes (`routers/cowork_agent/bff/connections.py`")])
        for toolkit, ids in cat.items():
            self.assertIn(f"`{toolkit}`", prose)
            for cid in ids:
                self.assertIn(f"`{cid}`", prose)

    def test_developing_guide_and_readme_describe_one_session_per_poll(self) -> None:
        from services.connections import poller
        dev = read("DEVELOPING.md")
        sub = squash(dev[dev.index("### 10.8 Connections polling"): dev.index("## 11. The Space Inbox")])
        self.assertIn("`mcp_client.McpSession`", sub)
        self.assertIn("(`poller.SESSION_LOST`)", sub)
        self.assertIn(poller.SESSION_LOST, sub)
        readme = read("space_ui/README.md")
        section = squash(readme[readme.index("### Connections polling"): readme.index("### Hand-editing")])
        self.assertIn(f'"{poller.SESSION_LOST}"', section)

    def test_identity_docs_describe_the_local_key(self) -> None:
        self.assertIn("COMPOSIO_BYO_API_KEY", read("DEVELOPING.md"))
        self.assertIn("COMPOSIO_BYO_API_KEY", read(".env.example"))

    def test_placement_rule_names_the_shared_space_modules(self) -> None:
        import importlib
        for mod in ("services.storage.flock", "services.storage.atomic_write", "services.storage.reader",
                    "services.storage.paths", "services.timestamps", "services.errors", "services.periodic",
                    "routers.cowork_agent.bff.errors"):
            importlib.import_module(mod)
        dev = read("DEVELOPING.md")
        layout = dev[dev.index("## 2. Repository layout"): dev.index("## 3. How dispatch works")]
        start = layout.index("services/  ")
        services_block = layout[start: layout.index("  cowork_agent/  ", start)]
        for name in ("  storage/", "timestamps.py", "errors.py", "periodic.py"):
            self.assertIn(name, services_block)
        self.assertNotIn("services/cowork_agent/local_state.py", dev)
        rule = squash(dev[dev.index("### Placement: cowork_agent/ is for the agent"):
                          dev.index("### One executor for external commands")])
        for mod in ("`services/storage/`", "`services/timestamps.py`", "`services/errors.py`",
                    "`services/periodic.py`", "`routers/cowork_agent/bff/errors.py`"):
            self.assertIn(mod, rule)
        # CLAUDE.md only imports AGENTS.md (one instruction file for every agent).
        self.assertEqual(read("CLAUDE.md").strip(), "@AGENTS.md")
        agents = squash(read("AGENTS.md"))
        for mod in ("`services/storage/`", "`services/periodic.py`"):
            self.assertIn(mod, agents)
        self.assertIsNone(DASHES.search(agents), "AGENTS.md")

    def test_readme_lists_the_shared_core_modules(self) -> None:
        readme = read("space_ui/README.md")
        table = readme[readme.index("## Files"): readme.index("## How it's served")]
        rows = {line.split("|")[1].strip(): line for line in table.splitlines() if line.startswith("| `")}
        # every function the table names is one the module exports
        ui = read("space_ui/js/core/ui.js")
        for fn in ("toast", "esc", "rel", "pills"):
            self.assertIn(f"`{fn}`", rows["`js/core/ui.js`"])
            self.assertRegex(ui, rf"export (function|const) {fn}\b")
        self.assertIn("`failText(res)`", rows["`js/core/api.js`"])
        self.assertIn("export function failText(", read("space_ui/js/core/api.js"))
        conn = read("space_ui/js/core/connections.js")
        for fn in ("every", "pollLine"):
            self.assertIn(f"`{fn}`", rows["`js/core/connections.js`"])
            self.assertIn(f"export function {fn}(", conn)
        self.assertIsNone(DASHES.search(table))


if __name__ == "__main__":
    unittest.main()
