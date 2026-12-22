"""Saved local servers inside OpenCode: the session config, the picker, a server that is down."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import lifecycle, local_models, model_servers as ms, models_status, providers_status
from services.cowork_agent.adapters.opencode.runtime import OpencodeRuntime, probe, runtime
from services.cowork_agent.adapters.opencode.runtime.config import session_config
from services.cowork_agent.storm.engine.catalog import Catalogs
from services.cowork_agent.storm.engine.catalog_rows import http_models
from tests.fakes import install, scenario
from tests.fakes.agy import acp as base
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import cases
from tests.fakes.opencode.servers import LMSTUDIO, OLLAMA, Servers, ollama, serve, tool_call

KEY = "sekrit-key"
LOCAL = "xo-home/qwen"


def api_models() -> list[dict]:
    """/api/models as the route serves OpenCode's: the core row builder over its runtime."""
    return http_models("opencode", runtime(), Catalogs())


@pytest.fixture(autouse=True)
def home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xr-", dir="/tmp") as root:
        for name in ("OPENCODE_DB", "OPENCODE_DISABLE_FREE_MODELS", "XDG_DATA_HOME", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QUIRQ_STATE_ROOT", f"{root}/state")
        monkeypatch.setenv("HOME", f"{root}/home")
        monkeypatch.setenv("XDG_DATA_HOME", f"{root}/data")
        (Path(root) / "work").mkdir()
        yield Path(root)


def up():
    return Servers(p11434=ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call}))


def save(key=None):
    return asyncio.run(ms.save("home", OLLAMA, key, None))


def config(**fields):
    return session_config(c.SessionSpec(cwd="/", **fields), plugin=None, prompt_file=None, role="", servers=ms.saved())


def installed(monkeypatch, home, steps):
    fake = install("opencode", home / "bin", scenario(steps, argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    return fake


def local_options(current=LOCAL):
    return cases.options(models=((LOCAL, "qwen"), ("fake/m1", "Fake One")), current=current)


def catalog(options, runs=1):
    return {"runs": [[*base.call("initialize", {"protocolVersion": 1, "authMethods": []}),
                      *base.call("session/new", {"sessionId": base.SID, "configOptions": options}, mcpServers=[]),
                      *cases.per_model(options),
                      *base.call("session/delete", {}, sessionId=base.SID)]] * runs, "argv": cases.probes()}


def test_saved_server_is_an_xo_provider_with_its_running_window(home):
    with serve(up()):
        save()
    assert config()["providers"] == {"xo-home": {
        "name": "Ollama", "package": "@opencode/ai/providers/openai-compatible", "settings": {"baseURL": OLLAMA},
        "models": {"qwen": {"name": "qwen", "limit": {"context": 70000, "output": 8192}, "capabilities": {"tools": True}}}}}


def test_key_by_env_reference_only(monkeypatch, home):
    with serve(up()):
        save(KEY)
    options = config()["providers"]["xo-home"]["settings"]
    assert options["apiKey"] == "{env:XO_OPENCODE_KEY_HOME}" and KEY not in json.dumps(config())
    fake = installed(monkeypatch, home, cases.handshake())
    seen = {}

    async def main():
        session = await OpencodeRuntime().open(c.SessionSpec(cwd=str(home / "work")), ScriptedHost(), session_id="cse_oc")
        run = fake.invocations()[-1]
        seen.update(run["env"], argv=run["argv"], config=Path(run["env"]["OPENCODE_CONFIG"]).read_text())
        await session.close()
    asyncio.run(main())
    assert seen["XO_OPENCODE_KEY_HOME"] == KEY and seen["argv"] == ["acp"] and KEY not in seen["config"]
    assert "{env:XO_OPENCODE_KEY_HOME}" in seen["config"]


def test_server_without_a_key_has_no_api_key(home):
    with serve(up()):
        save()
    assert "apiKey" not in config()["providers"]["xo-home"]["settings"]


def test_saved_models_in_the_picker_at_once(monkeypatch, home):
    fake = install("opencode", home / "bin", catalog(cases.options(), runs=2))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    written = []
    real = probe.write_config
    monkeypatch.setattr(probe, "write_config", lambda folder, config, *, isolated: (written.append(config), real(folder, config, isolated=isolated))[1])
    asyncio.run(models_status.available_models())
    with serve(up()):
        save(KEY)
    asyncio.run(models_status.available_models())
    assert "providers" not in written[0] and "xo-home" in written[1]["providers"]
    assert fake.invocations()[-1]["env"]["XO_OPENCODE_KEY_HOME"] == KEY


def test_picker_rows_say_which_server_they_run_on(monkeypatch, home):
    with serve(up()):
        save()
    fake = install("opencode", home / "bin", catalog(local_options()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    rows = {row["metadata"]["model"]: row["metadata"] for row in api_models()}
    assert (rows[LOCAL]["via"], rows[LOCAL]["local"]) == ("Ollama", True)
    assert "via" not in rows["fake/m1"] and "local" not in rows["fake/m1"]


def test_one_entry_per_local_model(monkeypatch, home):
    with serve(up()):
        save()
    seen = cases.options(models=(("ollama/qwen", "qwen"), (LOCAL, "qwen"), ("lmstudio/other", "other"), ("fake/m1", "Fake One")),
                         current=LOCAL)
    fake = install("opencode", home / "bin", catalog(seen))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    assert [m.id for m in asyncio.run(OpencodeRuntime().models())] == [LOCAL, "lmstudio/other", "fake/m1"]


def test_down_server_marks_its_models(monkeypatch, home):
    with serve(up()):
        save()
    fake = install("opencode", home / "bin", catalog(local_options(), runs=2))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    fix = ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA)
    with serve(Servers()):
        status = asyncio.run(models_status.get_models_status())
        tiles = asyncio.run(providers_status.get_providers_status())["api_keys"]
    assert status["models"] == [{"id": f"opencode/{LOCAL}", "status": "error", "fix": fix},
                                {"id": "opencode/fake/m1", "status": "ok"}]
    assert tiles == {"xo-home": {"connected": False, "label": "home"}}
    with serve(up()):
        assert [m["status"] for m in asyncio.run(models_status.get_models_status())["models"]] == ["ok", "ok"]
        assert asyncio.run(providers_status.get_providers_status())["api_keys"]["xo-home"]["connected"] is True


def test_several_servers_with_several_models(monkeypatch, home):
    chat = {"POST /v1/chat/completions": tool_call}
    home_windows, studio_windows = {"qwen": 70000, "shared": 131072}, {"llama": 100000, "shared": 65536}
    ps = {"models": [{"model": m, "context_length": w} for m, w in home_windows.items()]}
    listing = lambda windows: {"data": [{"id": m} for m in windows]}
    both = Servers(p11434=ollama(**{"GET /v1/models": listing(home_windows), "GET /api/ps": ps}, **chat),
                   p1234={"GET /api/v0/models": {"data": [{"id": m, "loaded_context_length": w} for m, w in studio_windows.items()]},
                          "GET /v1/models": listing(studio_windows), **chat})
    with serve(both):
        asyncio.run(ms.save("home", OLLAMA, None, None))
        asyncio.run(ms.save("studio", LMSTUDIO, None, None))
    providers = config()["providers"]
    assert {pid: {m: v["limit"]["context"] for m, v in p["models"].items()} for pid, p in providers.items()} == {
        "xo-home": home_windows, "xo-studio": studio_windows}
    ids = [f"xo-home/{m}" for m in home_windows] + [f"xo-studio/{m}" for m in studio_windows]
    fake = install("opencode", home / "bin", catalog(cases.options(models=[(i, i) for i in ids], current=ids[0]), runs=2))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    rows = {row["id"]: row["metadata"] for row in api_models()}
    assert {i: rows[f"opencode/{i}"]["via"] for i in ids} == {
        "xo-home/qwen": "Ollama", "xo-home/shared": "Ollama", "xo-studio/llama": "LM Studio", "xo-studio/shared": "LM Studio"}
    assert len(rows) == 4
    fix = ms.UNREACHABLE.format(title="LM Studio", base_url=LMSTUDIO)
    with serve(Servers(p11434=both.by_port[11434])):
        status = asyncio.run(models_status.get_models_status())
        tiles = asyncio.run(providers_status.get_providers_status())["api_keys"]
    assert {m["id"]: (m["status"], m.get("fix")) for m in status["models"]} == {
        "opencode/xo-home/qwen": ("ok", None), "opencode/xo-home/shared": ("ok", None),
        "opencode/xo-studio/llama": ("error", fix), "opencode/xo-studio/shared": ("error", fix)}
    assert tiles == {"xo-home": {"connected": True, "label": "home"}, "xo-studio": {"connected": False, "label": "studio"}}


def test_session_on_a_down_server_is_retryable_with_the_fix(monkeypatch, home):
    with serve(up()):
        save()
    installed(monkeypatch, home, cases.handshake())
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as refused:
            await OpencodeRuntime().open(c.SessionSpec(cwd=str(home / "work"), model=LOCAL), host, session_id="cse_oc")
        return refused.value
    with serve(Servers()):
        failure = asyncio.run(main())
    assert (failure.retryable, failure.message) == (True, ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA))
    assert host.launcher.spawned == []


def test_server_dies_mid_turn_names_the_fix(monkeypatch, home):
    servers = up()
    with serve(servers):
        save()
    chosen = local_options()
    installed(monkeypatch, home, [
        *cases.handshake(configured=chosen),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="model", value=LOCAL),
        base.prompt(), {"emit": {"jsonrpc": "2.0", "id": "$pid", "error": {"code": -32603, "message": "fetch failed"}}},
        base.prompt(), *base.say("back"), base.done()])

    async def turns(session):
        out = []
        for _ in range(2):
            await session.send(c.UserInput(text="go"))
            async with asyncio.timeout(10):
                async for event in session.events():
                    if isinstance(event, c.TurnFinished):
                        out.append(event)
                    elif isinstance(event, c.SessionIdle):      # only now does it take the next message
                        break
            servers.by_port = up().by_port
        return out

    async def main():
        session = await OpencodeRuntime().open(c.SessionSpec(cwd=str(home / "work"), model=LOCAL), ScriptedHost(), session_id="cse_oc")
        servers.by_port = {}
        try:
            return await turns(session)
        finally:
            await session.close()
    with serve(servers):
        first, second = asyncio.run(main())
    assert (first.status, first.error) == ("failed", ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA))
    assert second.status == "completed"


def test_logged_in_with_only_a_local_server(home, monkeypatch):
    monkeypatch.setenv("OPENCODE_DISABLE_FREE_MODELS", "1")
    assert not lifecycle.logged_in()
    with serve(up()):
        save()
    assert lifecycle.logged_in()


def test_a_slow_server_counts_as_down(monkeypatch, home):
    with serve(up()):
        save()

    async def stuck(*args):
        await asyncio.sleep(5)
    monkeypatch.setattr(local_models, "UP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(ms, "listing", stuck)
    assert asyncio.run(local_models.fixes()) == {"xo-home": ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA)}


def test_a_server_that_lists_in_a_few_seconds_is_up(home):
    # A tailnet server lists in ~1 s and slower on a cold first call; the up check waits as long as connecting did.
    with serve(up()):
        save()
    servers = up()

    async def slow(request):
        await asyncio.sleep(2)
        return servers(request)
    with serve(slow):
        assert asyncio.run(local_models.fixes()) == {"xo-home": None}


def test_the_up_check_reads_only_the_model_list(home):
    with serve(up()):
        save()
    servers = Servers(p11434={"GET /v1/models": {"data": [{"id": f"m{n}"} for n in range(30)] + [{"id": "qwen"}]}})
    with serve(servers):
        assert asyncio.run(local_models.fixes()) == {"xo-home": None}
    assert [r.url.path for r in servers.seen] == ["/v1/models"]


def test_discovered_twin_needs_a_loopback_host():
    here, elsewhere = {"base_url": OLLAMA}, {"base_url": "http://192.168.1.5:11434/v1"}
    assert local_models.discovered_twin("ollama/qwen", [here])
    assert not local_models.discovered_twin("ollama/qwen", [elsewhere])
    assert not local_models.discovered_twin("fake/m1", [here])
    assert not local_models.discovered_twin("llamacpp/m1", [{"base_url": "http://127.0.0.1:8080/v1"}])     # a user's own


MISSING = ("Ollama no longer lists qwen. Load it in Ollama again, or connect the server again to update its models.")


def test_a_model_the_server_no_longer_lists_has_its_own_fix(home):
    with serve(up()):
        save()
    with serve(Servers(p11434={"GET /v1/models": {"data": [{"id": "other"}]}})):
        assert asyncio.run(local_models.model_fixes()) == {LOCAL: MISSING}
        assert asyncio.run(local_models.fix_for(LOCAL)) == MISSING
        assert asyncio.run(local_models.fixes()) == {"xo-home": MISSING}


def test_a_server_level_fix_lands_on_every_model_row_and_the_session_check(home):
    with serve(up()):
        save()
    down = ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA)
    with serve(Servers()):
        assert asyncio.run(local_models.model_fixes()) == {LOCAL: down}
        assert asyncio.run(local_models.fix_for(LOCAL)) == down
        assert asyncio.run(local_models.fix_for("xo-home/not-saved")) == down
    with serve(Servers(p11434={"GET /v1/models": (401, {})})):
        assert asyncio.run(local_models.model_fixes()) == {LOCAL: "Ollama refused the key."}


def test_no_fix_for_a_model_of_no_saved_server(home):
    assert asyncio.run(local_models.fix_for("fake/m1")) is None


def test_a_listing_whose_data_is_not_a_list_is_empty_not_an_error(home):
    with serve(up()):
        save()
    for data in (None, "x", {"id": "qwen"}):
        with serve(Servers(p11434={"GET /v1/models": {"object": "list", "data": data}})):
            assert asyncio.run(local_models.model_fixes()) == {LOCAL: MISSING}
            assert asyncio.run(local_models.fix_for(LOCAL)) == MISSING
