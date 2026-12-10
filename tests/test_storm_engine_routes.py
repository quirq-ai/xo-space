"""Storm's first routes (ch 17 §2.1, §2.7; sedc 09 #9): /api/chat/status,
/api/chat/sessions*, /api/chat/runtimes*. Shapes, 404/422/501/503, and that
no storm path shadows another (H3). Driven in the engine's own event loop."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI

from routers.cowork_agent.storm import storm_routers
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.claude_code.runtime import ClaudeRuntime
from services.cowork_agent.storm import engine as storm_engine, health
from services.cowork_agent.storm.store import EngineLock
from tests.fakes import claude
from tests.storm_engine_kit import AGENT, SID, Kit, message


def app() -> FastAPI:
    application = FastAPI()
    for router in storm_routers:
        application.include_router(router)
    return application


class NoEffortChange(ClaudeRuntime):
    """A runtime whose feature list doesn't offer changing effort."""

    def features(self) -> c.FeatureList:
        listed = super().features()
        features = dict(listed.features)
        features["update.effort"] = c.FeatureSupport(support="unsupported", note="test")
        return dataclasses.replace(listed, features=features)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.kit = Kit()
        self.kit.scenario([*claude.initialize(), claude.user_message(), claude.init(SID),
                           *claude.text_turn(SID, "hi"), claude.idle(SID)],
                          argv=[claude.version(), claude.auth_status()])
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://127.0.0.1")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self.kit.close()

    async def test_status_and_sessions(self) -> None:
        kit = self.kit
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)

        status = (await self.client.get("/api/chat/status")).json()
        self.assertEqual(set(status), {"sessions", "queue", "pools", "review", "latency_ms"})
        self.assertEqual([(p["id"], p["state"]) for p in status["pools"]], [(f"{AGENT}:default", "open")])

        listed = (await self.client.get("/api/chat/sessions", params={"role": "plain"})).json()
        (row,) = listed["sessions"]
        self.assertEqual((row["id"], row["agent"], row["role"], row["permission_mode"]), (sid, AGENT, "plain", "ask"))
        self.assertIsNotNone(row["native_id"])
        self.assertEqual((await self.client.get("/api/chat/sessions", params={"role": "thread"})).json()["sessions"], [])
        self.assertEqual((await self.client.get("/api/chat/sessions", params={"after_seq": row["seq"]})).json()
                         ["sessions"], [])
        self.assertEqual((await self.client.get(f"/api/chat/sessions/{sid}")).json()["id"], sid)

        missing = await self.client.get("/api/chat/sessions/cse_nope")
        self.assertEqual((missing.status_code, missing.json()["detail"]["code"]), (404, "session_not_found"))
        self.assertEqual((await self.client.get("/api/chat/sessions", params={"limit": 0})).status_code, 422)

    async def test_ultra_passes_the_edge(self) -> None:
        kit = self.kit
        runtime = NoEffortChange(claude_home=kit.home / ".claude")
        kit.engine = await storm_engine.boot(runtimes=lambda a: runtime if a == AGENT else None, providers=[AGENT],
                                             clock=kit.clock)
        sid = await kit.session()
        reply = await self.client.patch(f"/api/chat/sessions/{sid}", json={"effort": "ultra"})
        self.assertEqual(reply.status_code, 501)            # past validation, refused by the feature list

    async def test_bad_effort_shape_is_422(self) -> None:
        sid = "cse_x"
        for bad in ("Low; rm", "x" * 33, ""):
            with self.subTest(bad):
                self.assertEqual((await self.client.patch(f"/api/chat/sessions/{sid}", json={"effort": bad}))
                                 .status_code, 422)

    async def test_patch_changes_what_the_feature_list_allows(self) -> None:
        kit = self.kit
        runtime = NoEffortChange(claude_home=kit.home / ".claude")
        kit.engine = await storm_engine.boot(runtimes=lambda a: runtime if a == AGENT else None, providers=[AGENT],
                                             clock=kit.clock)
        sid = await kit.session()

        changed = await self.client.patch(f"/api/chat/sessions/{sid}", json={"model": "haiku"})
        self.assertEqual((changed.status_code, changed.json()["model"]), (200, "haiku"))
        unknown = await self.client.patch(f"/api/chat/sessions/{sid}", json={"model": "gpt-9"})
        self.assertEqual((unknown.status_code, unknown.json()["detail"]["code"]), (400, "unsupported_model"))
        unsupported = await self.client.patch(f"/api/chat/sessions/{sid}", json={"effort": "high"})
        self.assertEqual(unsupported.status_code, 501)
        self.assertEqual(unsupported.json()["detail"]["code"], "unsupported")
        self.assertEqual(unsupported.json()["detail"]["feature"], "update.effort")
        changed_mode = await self.client.patch(f"/api/chat/sessions/{sid}", json={"permission_mode": "bypass"})
        self.assertEqual(changed_mode.status_code, 200)
        self.assertEqual((await kit.engine.get_session(sid))["permission_mode"], "bypass")
        extra = await self.client.patch(f"/api/chat/sessions/{sid}", json={"model": "haiku", "cwd": "/"})
        self.assertEqual(extra.status_code, 422)

        coordinator = await kit.engine.create_session(
            c.SessionSpec(cwd=str(kit.work), orchestration="coordinator",
                          permissions=c.PermissionPolicy(mode="deny_unasked")),
            agent=AGENT, role="project-coordinator", preset="project-coordinator",
            requires=("orchestration", "permissions.mode"))
        unasked = await self.client.patch(f"/api/chat/sessions/{coordinator}", json={"permission_mode": "auto"})
        self.assertEqual((unasked.status_code, unasked.json()["detail"]["code"]), (400, "spec_refused"))
        self.assertIn("permissions.mode", unasked.json()["detail"]["message"])
        self.assertEqual((await self.client.get(f"/api/chat/sessions/{coordinator}")).json()["permission_mode"],
                         "deny_unasked")

    async def test_engine_routes_answer_503_when_another_server_runs_the_engine(self) -> None:
        held = EngineLock.acquire()                 # another server, as far as this one can tell
        try:
            self.assertIsNone(await storm_engine.boot())
            for path in ("/api/chat/status", "/api/chat/sessions", "/api/chat/sessions/cse_x"):
                with self.subTest(path=path):
                    response = await self.client.get(path)
                    self.assertEqual((response.status_code, response.json()["detail"]["code"]),
                                     (503, "engine_elsewhere"))
        finally:
            held.release()

    async def test_runtimes_and_their_models(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_NAME": AGENT}):
            listed = (await self.client.get("/api/chat/runtimes")).json()["runtimes"]
        entry = next(r for r in listed if r["name"] == AGENT)
        self.assertEqual(([r["name"] for r in listed if r["default"]], listed[0]["name"]), ([AGENT], AGENT))
        with mock.patch.dict(os.environ, {"AGENT_NAME": "openclaw"}):    # an exception Space: threads still default
            others = (await self.client.get("/api/chat/runtimes")).json()["runtimes"]
        self.assertEqual([r["name"] for r in others if r["default"]], [others[0]["name"]])
        self.assertNotIn("openclaw", [r["name"] for r in others])
        self.assertEqual(entry["cli"]["logged_in"], True)
        self.assertEqual((entry["health"]["usable"], entry["health"]["logged_in"]), (True, True))
        self.assertEqual(entry["features"]["agent"], AGENT)
        self.assertIn("send_while_running", entry["features"]["features"])
        described, original = [], ClaudeRuntime.describe

        async def counted(runtime):
            described.append(runtime)
            return await original(runtime)
        with mock.patch.dict(os.environ, {"AGENT_NAME": AGENT}), mock.patch.object(ClaudeRuntime, "describe", counted):
            await self.client.get("/api/chat/runtimes")
        self.assertEqual(len(described), 1)        # health and the CLI's entry read one answer

        checks, release = [], asyncio.Event()

        async def hangs(runtime):
            checks.append(runtime)
            await release.wait()
            return await original(runtime)
        with mock.patch.dict(os.environ, {"AGENT_NAME": AGENT}), mock.patch.object(ClaudeRuntime, "describe", hangs), \
                mock.patch.object(health, "CHECK_WAIT_S", 0.05):
            slow = next(r for r in (await self.client.get("/api/chat/runtimes")).json()["runtimes"] if r["name"] == AGENT)
            again = next(r for r in (await self.client.get("/api/chat/runtimes")).json()["runtimes"] if r["name"] == AGENT)
            self.assertEqual(len(checks), 1)       # not cancelled at the bound: the second list joins the same check
            release.set()
            done = next(r for r in (await self.client.get("/api/chat/runtimes")).json()["runtimes"] if r["name"] == AGENT)
        self.assertEqual((slow["cli"], slow["error"]["code"], slow["health"]["usable"], slow["health"]["error"]["code"]),
                         (None, "slow", False, "slow"))       # bounded: one CLI that hangs holds no one's answer
        self.assertEqual(again["error"]["code"], "slow")
        self.assertEqual((slow["lifecycle"]["installed"], slow["lifecycle"]["actions"]),
                         (entry["lifecycle"]["installed"], entry["lifecycle"]["actions"]))   # its jobs and actions still said
        self.assertEqual(done["cli"]["logged_in"], True)
        models = (await self.client.get(f"/api/chat/runtimes/{AGENT}/models")).json()
        self.assertEqual(models["name"], AGENT)
        self.assertIn("haiku", [m["id"] for m in models["models"]])
        for name in ("nope", "openclaw"):              # unknown; an adapter without a runtime
            with self.subTest(name=name):
                response = await self.client.get(f"/api/chat/runtimes/{name}/models")
                self.assertEqual((response.status_code, response.json()["detail"]["code"]), (404, "unknown_runtime"))
        self.assertEqual((await self.client.get("/api/chat/runtimes/..%2F/models")).status_code, 404)

    async def _models_body(self, models: list, last_used: bool = False) -> dict:
        class Fake:
            async def models(self):
                return models

            def features(self):
                listed = {"models": c.FeatureSupport(support="native", behaviour="default_is_last_used")} if last_used else {}
                return mock.Mock(features=listed)
        with mock.patch("routers.cowork_agent.storm.runtimes.load_runtime", return_value=Fake()):
            return (await self.client.get(f"/api/chat/runtimes/{AGENT}/models")).json()

    async def test_models_route_marks_offered(self) -> None:
        body = await self._models_body([
            c.ModelInfo(id="own", name="Own", cli_choice=True),
            c.ModelInfo(id="a", name="A", effort_options=c.EffortOption.plain("low"), family="f"),
            c.ModelInfo(id="b", name="B", effort_options=c.EffortOption.plain("low"), family="f", family_default=True)])
        self.assertEqual({m["id"]: m["offered"] for m in body["models"]}, {"own": False, "a": False, "b": True})

    async def test_models_route_alias_rows(self) -> None:
        body = await self._models_body([c.ModelInfo(
            id="m", name="M", effort_options=c.EffortOption.plain("low", "high"), aliases={"m-high": "high", "m-plain": None})])
        rows = {m["id"]: m for m in body["models"]}
        self.assertEqual(rows["m-high"], {**rows["m"], "id": "m-high", "efforts": ["high"], "offered": False, "alias_of": "m",
                                          "is_default": False, "family_default": False, "default_effort": "high", "aliases": {},
                                          "effort_options": [{"id": "high", "label": "high", "description": None}]})
        self.assertEqual(set(rows["m-plain"]) - {"alias_of"}, set(rows["m"]))     # every row has one shape
        self.assertEqual(rows["m-plain"]["efforts"], ["low", "high"])                # implies no effort: the model's own
        self.assertTrue(rows["m"]["offered"])
        self.assertNotIn("alias_of", rows["m"])

    async def test_models_route_last_used_flag(self) -> None:
        models = [c.ModelInfo(id="m", name="M")]
        self.assertIs((await self._models_body(models, last_used=True))["default_is_last_used"], True)
        self.assertIs((await self._models_body(models))["default_is_last_used"], False)

    def test_storm_paths_shadow_nothing(self) -> None:
        """H3: no other route answers a storm path or sits under a storm
        parameter route, and literal segments come before parameter routes.
        The plain-chat routes in ``chat.py`` (PR 19) and the per-runtime
        routes in ``runtimes/`` count as storm's."""
        import server
        from fastapi.routing import iter_route_contexts
        from routers.cowork_agent import chat, remote_control, usage
        from routers.cowork_agent.runtimes import lifecycle, model_servers
        paths = server.app.openapi()["paths"]
        mine: dict[str, set[str]] = {}
        hidden: set[str] = set()
        def declared(router):
            for route in router.routes:
                if hasattr(route, "original_router"):
                    yield from declared(route.original_router)
                else:
                    yield route
        for router in (*storm_routers, chat.router, lifecycle.router, model_servers.router):
            for route in declared(router):
                if not route.include_in_schema:     # the comms endpoint, for the CLIs only (ch 17 §2.9)
                    hidden.add(route.path)
                    continue
                mine.setdefault(route.path, set()).update(m.lower() for m in route.methods)
        # Each runtime's remote control and usage extend storm's /api/chat/runtimes/{name} family.
        for ctx in iter_route_contexts([*remote_control.router.routes, *usage.router.routes]):
            if ctx.path.startswith("/api/chat/"):
                mine.setdefault(ctx.path, set()).update(m.lower() for m in ctx.methods)
        self.assertEqual(hidden, {"/mcp/space-comms"})
        self.assertFalse(hidden & set(paths))
        for path, methods in mine.items():
            with self.subTest(path=path):
                self.assertTrue(path.startswith("/api/chat/"))
                self.assertEqual(set(paths[path]), methods)          # nobody else's handler on it
        prefixes = {p.split("{")[0] for p in mine if "{" in p}
        self.assertEqual([p for p in paths if p not in mine and any(p.startswith(x) for x in prefixes)], [])
        order = list(mine)
        self.assertLess(order.index("/api/chat/sessions"), order.index("/api/chat/sessions/{session_id}"))
        # No parameter route one segment under /api/chat/ could catch prompt, abort or active.
        self.assertEqual([p for p in paths if p.count("/") == 3 and p.startswith("/api/chat/{")], [])
        self.assertEqual({p: set(paths[p]) for p in ("/api/chat/prompt", "/api/chat/abort", "/api/chat/active")},
                         {"/api/chat/prompt": {"post"}, "/api/chat/abort": {"post"}, "/api/chat/active": {"get"}})
        self.assertNotIn("/api/chat/respond", paths)               # removed (ch 17 §3)
        active = [ctx.route for ctx in iter_route_contexts(server.app.router.routes)
                  if getattr(ctx.route, "path", None) == "/api/chat/active"]
        self.assertEqual([r.endpoint for r in active], [chat.chat_active])       # one handler, the real one

if __name__ == "__main__":
    unittest.main()
