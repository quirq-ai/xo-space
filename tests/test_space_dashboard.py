from __future__ import annotations

import unittest
from unittest.mock import patch

from services.cowork_agent.visualizer import categorized_graph


class CategorizedGraphTests(unittest.TestCase):
    def test_classifier_uses_project_signals_and_allows_multiple_memberships(
        self,
    ) -> None:
        with patch.object(categorized_graph, "_saved_memberships", return_value=[]):
            memberships = categorized_graph.classify_project(
                "research-platform",
                [
                    "research-platform/package.json",
                    "research-platform/src/app.ts",
                    "research-platform/papers/results.ipynb",
                ],
            )

        self.assertEqual("research", memberships[0])
        self.assertIn("engineering", memberships)

    def test_manual_category_is_primary_and_old_aliases_are_supported(
        self,
    ) -> None:
        with patch.object(
            categorized_graph,
            "read_json",
            return_value={
                "category": "customer",
                "classification": {"categories": ["app", "docs"]},
            },
        ):
            memberships = categorized_graph.classify_project(
                "ambiguous",
                ["ambiguous/package.json", "ambiguous/README.md"],
            )

        self.assertEqual("marketing", memberships[0])
        self.assertIn("engineering", memberships)
        self.assertIn("documentation", memberships)

    def test_project_shape_is_independent_from_environment_membership(
        self,
    ) -> None:
        self.assertEqual(
            ("slab", "Slides"),
            categorized_graph._project_shape(["proposal/deck.pptx"]),
        )
        self.assertEqual(
            ("stack", "Docs"),
            categorized_graph._project_shape(
                ["handbook/README.md", "handbook/guide.md"]
            ),
        )
        self.assertEqual(
            ("disc", "App"),
            categorized_graph._project_shape(
                ["service/package.json", "service/src/app.ts"]
            ),
        )

    def test_builder_collapses_files_to_one_project_node(self) -> None:
        source = {
            "meta": {"workspace": "/tmp/xo-projects"},
            "hubs": [
                {"id": "p_app", "cat": "p_app", "label": "App"},
                {"id": "p_docs", "cat": "p_docs", "label": "Docs"},
            ],
            "groups": [
                {"id": "g_app_root", "cat": "p_app"},
                {"id": "g_docs_root", "cat": "p_docs"},
            ],
            "leaves": [
                {
                    "group": "g_app_root",
                    "path": "app/package.json",
                    "date": "2026-07-01",
                },
                {
                    "group": "g_app_root",
                    "path": "app/src/main.ts",
                    "date": "2026-07-02",
                },
                {
                    "group": "g_docs_root",
                    "path": "docs/README.md",
                    "date": "2026-07-03",
                },
                {
                    "group": "g_docs_root",
                    "path": "docs/guide.md",
                    "date": "2026-07-04",
                },
            ],
        }

        with (
            patch.object(
                categorized_graph, "build_space_data", return_value=source
            ),
            patch.object(
                categorized_graph, "_saved_memberships", return_value=[]
            ),
        ):
            payload = categorized_graph.build_categorized_graph()

        self.assertEqual(2, len(payload["leaves"]))
        self.assertEqual(5, len(payload["hubs"]))
        self.assertEqual(
            {
                "engineering",
                "ops",
                "documentation",
                "research",
                "marketing",
            },
            set(payload["categories"]),
        )
        by_id = {leaf["id"]: leaf for leaf in payload["leaves"]}
        self.assertEqual("g_engineering", by_id["app"]["group"])
        self.assertEqual("g_documentation", by_id["docs"]["group"])
        self.assertEqual(["engineering"], by_id["app"]["clusters"])
        self.assertEqual("output", by_id["app"]["xotype"])


if __name__ == "__main__":
    unittest.main()
