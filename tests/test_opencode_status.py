"""OpenCode's models, models-status, providers-status and channels-status capabilities."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from services.cowork_agent.adapters.cli_status import CliStatusError
from services.cowork_agent.adapters.opencode import channels_status, models, models_status, providers_status
from services.cowork_agent.adapters.opencode.runtime import runtime
from services.cowork_agent.storm.engine.catalog import Catalogs
from services.cowork_agent.storm.engine.catalog_rows import http_models
from tests.fakes import install
from services.cowork_agent.adapters.opencode import model_servers as ms
from tests.fakes.opencode import cases, db
from tests.fakes.opencode.servers import OLLAMA, Servers, ollama, serve, tool_call


def api_models() -> list[dict]:
    """/api/models as the route serves OpenCode's: the core row builder over its runtime."""
    return http_models("opencode", runtime(), Catalogs())


@pytest.fixture(autouse=True)
def home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xr-", dir="/tmp") as root:
        for name in ("OPENCODE_DB", "OPENCODE_DISABLE_FREE_MODELS", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QUIRQ_STATE_ROOT", f"{root}/state")
        monkeypatch.setenv("HOME", f"{root}/home")
        monkeypatch.setenv("XDG_DATA_HOME", f"{root}/data")
        monkeypatch.setenv("XO_PROJECTS_ROOT", f"{root}/projects")
        yield Path(root)


def with_catalog(monkeypatch, home):
    fake = install("opencode", home / "bin", cases.catalog())
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))


def test_free_models_listed_without_login(monkeypatch, home):
    with_catalog(monkeypatch, home)
    rows = api_models()
    assert [(row["id"], row["name"], row["provider_id"]) for row in rows] == [
        ("opencode/fake/m1", "Fake One", "opencode"), ("opencode/fake/m2", "Fake Two", "opencode")]
    assert set(rows[0]) == {"id", "name", "provider_id", "capabilities", "pricing", "metadata"}
    assert rows[0]["metadata"]["default"] is True


def test_status_ok_for_listed_models(monkeypatch, home):
    with_catalog(monkeypatch, home)
    assert asyncio.run(models_status.get_models_status()) == {
        "default": "opencode/fake/m1", "models": [{"id": "opencode/fake/m1", "status": "ok"},
                                                   {"id": "opencode/fake/m2", "status": "ok"}]}


def test_a_status_read_past_its_timeout_says_so_and_the_list_still_lands(monkeypatch, home):
    landed = []

    async def slow():
        await asyncio.sleep(0.2)
        landed.append(True)
        return []
    monkeypatch.setattr(models_status, "available_models", slow)

    async def main():
        with pytest.raises(CliStatusError) as late:
            await models_status.get_models_status(timeout=0.01)
        assert late.value.code == "timeout" and not landed
        await asyncio.sleep(0.4)
        assert landed
    asyncio.run(main())


def test_status_is_empty_not_signed_out_when_listing_fails(monkeypatch, home):
    fake = install("opencode", home / "bin", {"runs": [[{"exit": 1}]], "argv": cases.probes()})
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    assert asyncio.run(models_status.get_models_status()) == {"default": None, "models": []}


def test_every_saved_local_model_has_a_row_even_when_the_probe_fails(monkeypatch, home):
    fake = install("opencode", home / "bin", {"runs": [[{"exit": 1}]], "argv": cases.probes()})
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    table = ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        asyncio.run(ms.save("home", OLLAMA, None, None))
        assert asyncio.run(models_status.get_models_status()) == {
            "default": None, "models": [{"id": "opencode/xo-home/qwen", "status": "ok"}]}
    with serve(Servers()):
        rows = asyncio.run(models_status.get_models_status())["models"]
    assert [(r["id"], r["status"]) for r in rows] == [("opencode/xo-home/qwen", "error")]
    assert rows[0]["fix"] == ms.UNREACHABLE.format(title="Ollama", base_url=OLLAMA)


def test_a_probed_local_model_is_not_listed_twice(monkeypatch, home):
    with_catalog(monkeypatch, home)
    view = models_status.build_status_view(asyncio.run(models.available_models()), {"fake/m1": None, "xo-x/y": "gone"})
    assert [r["id"] for r in view["models"]] == ["opencode/fake/m1", "opencode/fake/m2", "opencode/xo-x/y"]
    assert view["models"][2] == {"id": "opencode/xo-x/y", "status": "error", "fix": "gone"}


def test_account_tile_names_the_workspace(home):
    assert asyncio.run(providers_status.get_providers_status()) == {
        "agent": "opencode", "oauth": {"opencode": {"connected": False, "label": None}}, "api_keys": {}}
    conn = db.create(home / "data")
    conn.execute("INSERT INTO credential VALUES ('c1', 'opencode', 'device', 'Team', 'SECRET', 1)")
    conn.commit()
    conn.close()
    status = asyncio.run(providers_status.get_providers_status())
    assert status["oauth"] == {"opencode": {"connected": True, "label": "Team"}}
    assert "SECRET" not in str(status)


def test_account_tile_follows_the_enabled_flag(home):
    xo_json = home / "projects" / ".xo" / "xo.json"
    xo_json.parent.mkdir(parents=True)
    for enabled in (True, False):
        xo_json.write_text(json.dumps({"models": {"oauth": {"opencode": {"enabled": enabled}}}}))
        status = asyncio.run(providers_status.get_providers_status())
        assert ("opencode" in status["oauth"]) is enabled


def test_channels_empty():
    assert asyncio.run(channels_status.get_channels_status()) == {"channels": []}
