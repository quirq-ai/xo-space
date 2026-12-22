"""The private names the doctor borrows from other modules still exist.

Copying a safety rule is worse than importing a private name, so the doctor
imports three. A rename must fail here, loudly and in one place, rather than
at server start (routers/cowork_agent/__init__.py imports the doctor router).
"""

from __future__ import annotations

import importlib
import unittest


class PrivateSeamsTests(unittest.TestCase):
    SEAMS = (
        ("services.cowork_agent.project_layout", "_is_safe_runtime_key"),
        ("services.cowork_agent.quirq_catalog", "_stale_after_seconds"),
        ("services.cowork_agent.visualizer.migrate", "_pending_sources"),
        ("services.cowork_agent.runtime_config", "_as_bool"),
        ("services.connections.service", "_live_last_error"),
    )

    def test_every_borrowed_private_name_exists_and_is_callable(self) -> None:
        for module_name, attribute in self.SEAMS:
            with self.subTest(seam=f"{module_name}.{attribute}"):
                module = importlib.import_module(module_name)
                self.assertTrue(callable(getattr(module, attribute, None)))

    def test_borrowed_private_state_exists(self) -> None:
        module = importlib.import_module("services.cowork_agent.github_poller")
        self.assertIsInstance(getattr(module, "_cooldowns", None), dict)


if __name__ == "__main__":
    unittest.main()
