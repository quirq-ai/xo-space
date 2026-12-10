"""OpenCode's runtime: what it supports, how it opens a session, how it lists models."""

import asyncio
import json
import os
import tempfile
from pathlib import Path

import pytest

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import runtime as runtime_module
from services.cowork_agent.adapters.opencode.runtime import OpencodeRuntime
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from tests.fakes import install, scenario
from tests.fakes.agy import acp as base
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import cases


@pytest.fixture(autouse=True)
def home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xr-", dir="/tmp") as root:
        for name in ("OPENCODE_DB", "OPENCODE_DISABLE_FREE_MODELS", "XDG_DATA_HOME", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QUIRQ_STATE_ROOT", f"{root}/state")
        monkeypatch.setenv("HOME", f"{root}/home")
        (Path(root) / "work").mkdir()
        yield Path(root)


def installed(monkeypatch, home, steps, *, version=cases.acp.VERSION):
    fake = install("opencode", home / "bin", scenario(steps, argv=cases.probes(version)))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    return fake


def spec(home, **fields):
    return c.SessionSpec(cwd=str(home / "work"), **fields)


def opened(home, **fields):
    async def main():
        host = ScriptedHost()
        session = await OpencodeRuntime().open(spec(home, **fields), host, session_id="cse_oc")
        try:
            return host, session
        finally:
            await session.close()
    return asyncio.run(main())


def test_modes_enforced_by_cli_or_hook():
    for mode in ("ask", "accept_edits", "deny_unasked", "auto", "auto_reviewed", "bypass"):
        report = OpencodeRuntime().check(c.SessionSpec(cwd="/", permissions=c.PermissionPolicy(mode=mode)))
        assert report.weakest("permissions.mode").enforced_by in ("cli", "hook"), mode


def test_coordinators_stay_in_deny_unasked():
    with pytest.raises(c.SpecRefused):
        OpencodeRuntime().check(c.SessionSpec(cwd="/", orchestration="coordinator",
                                              permissions=c.PermissionPolicy(mode="auto")))


def test_handled_spec_fields_are_native():
    report = OpencodeRuntime().check(c.SessionSpec(
        cwd="/", add_dirs=("/extra",), isolation="isolated", system_prompt=c.SystemPrompt(text="x", mode="replace")))
    assert {item.feature: item.support for item in report.items if item.feature in
            ("add_dirs", "isolated", "replace_prompt")} == {"add_dirs": "native", "isolated": "native",
                                                            "replace_prompt": "native"}
    ephemeral = OpencodeRuntime().check(c.SessionSpec(cwd="/", persist=False))
    assert ephemeral.weakest("ephemeral").support == "emulated"


def test_a_system_prompt_is_native_even_when_strict():
    for mode in ("append", "replace"):
        report = OpencodeRuntime().check(c.SessionSpec(cwd="/", strict=True, permissions=c.PermissionPolicy(mode="auto"),
                                                      system_prompt=c.SystemPrompt(text="x", mode=mode)))
        assert report.weakest("system_prompt").support == "native"
        assert [i for i in report.items if i.mechanism == "ACP text context"] == []


def test_the_feature_list_says_auto_has_no_classifier():
    auto = OpencodeRuntime().features().features["permissions.auto"]
    assert (auto.support, auto.note) == ("native", "approves all not denied; no classifier")


def test_unsupported_fields_are_refused():
    for fields in ({"permissions": c.PermissionPolicy(sandbox="read_only")}, {"permissions": c.PermissionPolicy(sandbox="workspace_write")},
                   {"output_schema": {"type": "object"}}, {"fork": True}, {"extensions": {"x": 1}},
                   {"host_tools": (c.HostTool(name="t", description="d", input_schema={}),)}):
        with pytest.raises(c.SpecRefused):
            OpencodeRuntime().check(c.SessionSpec(cwd="/", **fields))


def test_sandbox_refused():
    with pytest.raises(c.SpecRefused) as refused:
        OpencodeRuntime().check(c.SessionSpec(cwd="/", permissions=c.PermissionPolicy(sandbox="read_only")))
    assert "permissions.sandbox" in str(refused.value)


def test_open_writes_config_and_env(monkeypatch, home):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-secret")
    fake = installed(monkeypatch, home, cases.handshake(hello=True))
    seen = {}

    async def main():
        session = await OpencodeRuntime().open(spec(home, env={"FROM_SPEC": "1"}), ScriptedHost(), session_id="cse_oc")
        run = fake.invocations()[-1]
        seen.update(run["env"], argv=run["argv"], config=Path(run["env"]["OPENCODE_CONFIG"]).read_text())
        await session.close()
    asyncio.run(main())
    assert seen["argv"] == ["acp"]
    assert (seen["OPENROUTER_API_KEY"], seen["FROM_SPEC"]) == ("or-secret", "1")
    assert (seen["OPENCODE_DISABLE_AUTOUPDATE"], seen["OPENCODE_FLAGS"]) == ("1", "-console_watches,-artifacts")
    assert seen["XO_OPENCODE_SOCKET"].endswith("gate.sock")
    assert "OPENCODE_DB" not in seen and "OPENCODE_DISABLE_FREE_MODELS" not in seen
    config = json.loads(seen["config"])
    assert config["update"] == "disable" and config["share"] == "disabled" and Path(config["plugins"][0]).name == "plugin"
    assert "or-secret" not in seen["config"]


def test_no_hello_refuses_with_the_version(monkeypatch, home):
    fake = installed(monkeypatch, home, cases.handshake(hello=False))
    quick = OpencodeGate.activated
    monkeypatch.setattr(OpencodeGate, "activated", lambda self, timeout=0.2: quick(self, 0.2))
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as refused:
            await OpencodeRuntime().open(spec(home), host, session_id="cse_oc")
        return refused.value
    failure = asyncio.run(main())
    assert (failure.code, failure.message.startswith("2.5.0 didn't load XO's plugin")) == ("spec_refused", True)
    for process in host.launcher.spawned:
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
    assert [run for run in fake.invocations() if run.get("mismatch")] == []


COMMS = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:1/mcp", terminal_tools=("reply",))


def listed(status, name="xo_comms"):
    return [{"name": name, "status": {"status": status}}]


def refused(monkeypatch, home, steps, **fields):
    installed(monkeypatch, home, steps)
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as raised:
            await OpencodeRuntime().open(spec(home, **fields), host, session_id="cse_oc")
        return raised.value
    failure = asyncio.run(main())
    for process in host.launcher.spawned:
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
    return failure


def test_comms_failed_is_retryable(monkeypatch, home):
    failure = refused(monkeypatch, home, cases.handshake(servers=listed("failed")), mcp_servers=(COMMS,))
    assert (failure.code, failure.retryable) == ("protocol", True)
    assert failure.message == ("OpenCode can't use the conversation tools on xo_comms (failed); "
                               "XO will retry with backoff")


def test_optional_server_doesnt_gate(monkeypatch, home):
    optional = c.McpServer(name="extra", transport="http", url="http://127.0.0.1:1/mcp")
    installed(monkeypatch, home, cases.handshake(servers=listed("failed", "extra")))
    _, session = opened(home, mcp_servers=(optional,))
    assert session.state == "closed"


def test_pending_comms_waits(monkeypatch, home):
    installed(monkeypatch, home, [*cases.handshake(servers=listed("pending")),
                                  {"gate": {"expect": {"op": "mcp_status"}, "send": {"op": "mcp", "servers": listed("connected")}}}])
    _, session = opened(home, mcp_servers=(COMMS,))
    assert session.state == "closed"


def test_pending_comms_gives_up(monkeypatch, home):
    monkeypatch.setattr(runtime_module, "COMMS_WAIT_S", 0.3)
    failure = refused(monkeypatch, home, cases.handshake(servers=listed("pending")), mcp_servers=(COMMS,))
    assert (failure.code, failure.retryable, "(pending)" in failure.message) == ("protocol", True, True)


def test_refused_when_model_swapped(monkeypatch, home):
    installed(monkeypatch, home, [*cases.handshake(),
                                  *base.call("session/set_config_option", {"configOptions": cases.options()},
                                             configId="model", value="fake/m2")])
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as raised:
            await OpencodeRuntime().open(spec(home, model="fake/m2"), host, session_id="cse_oc")
        return raised.value
    failure = asyncio.run(main())
    assert (failure.code, failure.message) == ("spec_refused", "Your OpenCode workspace replaced the model fake/m2 with fake/m1")


def test_too_old_cli(monkeypatch, home):
    installed(monkeypatch, home, [], version="2.4.9")
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as refused:
            await OpencodeRuntime().open(spec(home), host, session_id="cse_oc")
        return refused.value
    assert asyncio.run(main()).code == "cli_too_old"
    assert host.launcher.spawned == []


def test_start_sends_opencode_params(monkeypatch, home):
    extra = str(home / "extra")
    fake = installed(monkeypatch, home, cases.handshake(additionalDirectories=[extra],
                                                          configured=cases.options(efforts=("low", "high"))))
    _, session = opened(home, add_dirs=(extra,))
    assert [run.get("mismatch") for run in fake.invocations()] == [None, None]
    assert session._options == cases.options(efforts=("low", "high"))


def test_open_applies_model_and_effort(monkeypatch, home):
    chosen = cases.options(current="fake/m2", efforts=("low", "high"))
    installed(monkeypatch, home, [
        *cases.handshake(configured=cases.options(efforts=("low", "high"))),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="model", value="fake/m2"),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="effort", value="high")])
    _, session = opened(home, model="fake/m2", effort="xhigh")
    assert (session.spec.model, session.spec.effort) == ("fake/m2", "high")


def test_models_from_config_options(monkeypatch, home):
    fake = install("opencode", home / "bin", cases.catalog())
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    found = asyncio.run(OpencodeRuntime().models())
    assert [(m.id, m.name, m.is_default) for m in found] == [("fake/m1", "Fake One", True), ("fake/m2", "Fake Two", False)]
    assert [run.get("mismatch") for run in fake.invocations()] == [None, None]


def test_models_offline_is_retryable(monkeypatch, home):
    fake = install("opencode", home / "bin", scenario([{"exit": 1}], argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    with pytest.raises(c.RuntimeFailure) as failed:
        asyncio.run(OpencodeRuntime().models())
    assert (failed.value.code, failed.value.retryable, failed.value.message) == (
        "protocol", True, "Couldn't list OpenCode's models")


def test_history_is_read_from_the_db(monkeypatch, home):
    from tests.fakes.opencode import db
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    root, child = db.write_session(home / "data", with_child=True)
    runtime = OpencodeRuntime()

    async def main():
        listed = await runtime.list_sessions(limit=5)
        runs = await runtime.list_runs(root)
        page = await runtime.read_run(root, child)
        with pytest.raises(c.RuntimeFailure) as missing:
            await runtime.read_run(root, "ses_nope")
        return listed, runs, page, missing.value
    listed, runs, page, missing = asyncio.run(main())
    assert [s.native_id for s in listed] == [root] and [r.run_id for r in runs] == [child]
    assert page.items and missing.code == "session_not_found"


def probe_steps(models=cases.options()):
    return [*base.call("initialize", {"protocolVersion": 1, "authMethods": []}),
            *base.call("session/new", {"sessionId": base.SID, "configOptions": models}, mcpServers=[]),
            *base.call("session/delete", {}, sessionId=base.SID)]


def test_no_model_offered_is_retryable(monkeypatch, home):
    fake = install("opencode", home / "bin", scenario(probe_steps(models=[]), argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    with pytest.raises(c.RuntimeFailure) as failed:
        asyncio.run(OpencodeRuntime().models())
    assert (failed.value.retryable, failed.value.message) == (True, "Couldn't list OpenCode's models")


def test_models_are_listed_again_when_a_provider_key_changes(monkeypatch, home):
    fake = install("opencode", home / "bin", {"runs": [probe_steps(), probe_steps()], "argv": cases.probes()})
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    runtime = OpencodeRuntime()

    async def main():
        await runtime.models()
        await runtime.models()
        monkeypatch.setenv("OPENROUTER_API_KEY", "or-secret")
        await runtime.models()
    asyncio.run(main())
    assert len([run for run in fake.invocations() if run["argv"] == ["acp"]]) == 2


def test_an_auth_error_from_session_new_is_auth_required(monkeypatch, home):
    steps = [*base.call("initialize", {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": [{"id": "opencode-login"}]}),
             *base.refuse("session/new", "authentication required", code=-32000)]
    installed(monkeypatch, home, steps)
    with pytest.raises(c.RuntimeFailure) as failed:
        opened(home)
    assert failed.value.code == "auth_required" and "opencode auth login" in failed.value.message
