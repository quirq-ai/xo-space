"""The one row builder: /api/models' rows field by field, a runtime's models route (aliases inside a model's
row) and comms' list_models."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine import catalog_rows
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs

MODELS = [c.ModelInfo(id="big", name="Big", is_default=True, default_effort="high", aliases={"big-x": "high"},
                      effort_options=(c.EffortOption(id="low", label="Low"), c.EffortOption(id="high", label="High",
                                                                                            description="deep"))),
          c.ModelInfo(id="local/q", takes_effort=False, source="Ollama")]
MANIFEST = SimpleNamespace(model_prefix="rt", model_capabilities={"max_context": 1000})


class RowsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = Catalog.of("rt", MODELS)
        patcher = mock.patch.object(catalog_rows, "get_agent", return_value=MANIFEST)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_http_rows_keep_api_models_shape_field_by_field(self) -> None:
        self.assertEqual(catalog_rows.http_rows(self.catalog), [
            {"id": "rt/big", "name": "Big", "provider_id": "rt", "capabilities": {"max_context": 1000},
             "pricing": {"prompt": 0, "completion": 0},
             "metadata": {"model": "big", "efforts": ["low", "high"], "offered": True, "default": True,
                          "effort_options": [{"id": "low", "label": "Low", "description": None},
                                             {"id": "high", "label": "High", "description": "deep"}]}},
            {"id": "rt/local/q", "name": "local/q", "provider_id": "rt", "capabilities": {"max_context": 1000},
             "pricing": {"prompt": 0, "completion": 0},
             "metadata": {"model": "local/q", "efforts": [], "effort_options": [], "offered": True, "default": False,
                          "via": "Ollama", "local": True}}])

    def test_runtime_rows_keep_aliases_inside_their_models_row(self) -> None:
        rows = catalog_rows.runtime_rows(self.catalog)
        self.assertEqual([r["id"] for r in rows], ["big", "local/q"])
        self.assertEqual((rows[0]["aliases"], rows[0]["offered"], rows[0]["efforts"]), ({"big-x": "high"}, True,
                                                                                       ("low", "high")))
        self.assertNotIn("alias_of", rows[0])

    def test_agent_rows_are_the_offered_models_with_their_efforts(self) -> None:
        self.assertEqual(catalog_rows.agent_rows(self.catalog), [
            {"id": "big", "name": "Big", "description": None, "is_default": True, "default_effort": "high",
             "efforts": [{"id": "low", "label": "Low", "description": None},
                         {"id": "high", "label": "High", "description": "deep"}]},
            {"id": "local/q", "name": None, "description": None, "is_default": False, "default_effort": None,
             "efforts": []}])

    def test_http_models_reads_through_the_store_and_lists_nothing_on_a_failure(self) -> None:
        async def models():
            return MODELS
        catalogs = Catalogs()
        rows = catalog_rows.http_models("rt", SimpleNamespace(name="rt", models=models), catalogs)
        self.assertEqual([r["id"] for r in rows], ["rt/big", "rt/local/q"])
        self.assertEqual(catalogs.label("rt", "big", "high"), "High")       # the read labels views too

        async def broken():
            raise c.RuntimeFailure("cli_missing", "gone")
        with self.assertLogs("services.cowork_agent.storm.engine.catalog_rows", "WARNING"):
            self.assertEqual(catalog_rows.http_models("rt", SimpleNamespace(name="rt", models=broken), catalogs), [])

    def test_the_api_models_route_lists_a_runtimes_rows_else_the_agents_capability(self) -> None:
        from fastapi.testclient import TestClient
        from fastapi import FastAPI
        from routers.cowork_agent import config
        from services.cowork_agent.storm import engine as storm_engine

        async def models():
            return MODELS
        app = FastAPI()
        app.include_router(config.router)
        client, catalogs = TestClient(app), Catalogs()
        with mock.patch.object(config, "try_load_capability", return_value=None), \
                mock.patch.object(config, "get_active_agent", return_value=SimpleNamespace(name="rt")), \
                mock.patch.object(config, "load_runtime", return_value=SimpleNamespace(name="rt", models=models)), \
                mock.patch.object(storm_engine, "catalogs", return_value=catalogs):
            self.assertEqual([r["id"] for r in client.get("/api/models").json()], ["rt/big", "rt/local/q"])
            self.assertEqual(catalogs.label("rt", "big", "low"), "Low")         # read through the engine's store
            with mock.patch.object(config, "load_runtime", return_value=None):
                self.assertEqual(client.get("/api/models").json(), [])
        listed = SimpleNamespace(list_models=lambda: [{"id": "profile"}])
        with mock.patch.object(config, "try_load_capability", return_value=listed):
            self.assertEqual(client.get("/api/models").json(), [{"id": "profile"}])

    def test_last_used(self) -> None:
        def runtime(behaviour):
            return SimpleNamespace(features=lambda: SimpleNamespace(features={"models": SimpleNamespace(
                behaviour=behaviour)}))
        self.assertTrue(catalog_rows.last_used(runtime(catalog_rows.LAST_USED)))
        self.assertFalse(catalog_rows.last_used(runtime(None)))
        self.assertFalse(catalog_rows.last_used(None))


def test_saved_models_round_trip_every_field():
    import dataclasses
    from services.cowork_agent.adapters.kept_check import saved_models
    raw = [dataclasses.asdict(m) for m in MODELS]
    assert saved_models(raw) == MODELS
