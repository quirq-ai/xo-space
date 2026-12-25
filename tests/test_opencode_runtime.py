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
from services.cowork_agent.adapters.opencode.runtime import env as env_module
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from tests.fakes import install, scenario
from tests.fakes.agy import acp as base
from tests.fakes.host import ScriptedHost
from tests.fakes.opencode import cases


PROVIDERS = {"openrouter": {"env": ["OPENROUTER_API_KEY"]}, "deepseek": {"env": ["DEEPSEEK_API_KEY"], "models": {}}}


@pytest.fixture(autouse=True)
def home(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xr-", dir="/tmp") as root:
        for name in ("OPENCODE_DB", "OPENCODE_DISABLE_FREE_MODELS", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
                     "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QUIRQ_STATE_ROOT", f"{root}/state")
        monkeypatch.setenv("HOME", f"{root}/home")
        (Path(root) / "work").mkdir()
        listed = Path(root) / "home" / ".cache" / "opencode" / "models.json"
        listed.parent.mkdir(parents=True)
        listed.write_text(json.dumps(PROVIDERS))
        monkeypatch.setattr(env_module, "_names", None)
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
    for mode in ("ask", "accept_edits", "deny_unasked", "auto", "bypass"):
        report = OpencodeRuntime().check(c.SessionSpec(cwd="/", permissions=c.PermissionPolicy(mode=mode)))
        assert report.weakest("permissions.mode").enforced_by in ("cli", "hook"), mode


def test_coordinators_stay_in_deny_unasked():
    with pytest.raises(c.SpecRefused):
        OpencodeRuntime().check(c.SessionSpec(cwd="/", orchestration="coordinator",
                                              permissions=c.PermissionPolicy(mode="auto")))


COORDINATOR_DENY = ("edit", "create", "delete", "web_fetch", "web_search", "worktree", "schedule")


def try_spec(*extra):
    return c.SessionSpec(cwd="/", orchestration="coordinator", permissions=c.PermissionPolicy(mode="deny_unasked"),
                         tools=c.ToolPolicy(preset="read_only", deny=(*COORDINATOR_DENY, *extra)))


def test_a_try_opens_with_an_agent_that_denies_more():
    for extra in (("shell",), ("subagents", "ask_user"), ("shell:git push",), ("mcp:github/*",)):
        report = OpencodeRuntime().check(try_spec(*extra))
        assert report.weakest("tools.deny").enforced_by == "hook", extra


def test_a_try_still_refuses_a_deny_xo_cannot_keep():
    with pytest.raises(c.SpecRefused):
        OpencodeRuntime().check(try_spec("native:lsp"))
    with pytest.raises(c.SpecRefused):      # outside a Try, a deny is still OpenCode's to keep, which it can't
        OpencodeRuntime().check(c.SessionSpec(cwd="/", permissions=c.PermissionPolicy(mode="ask"),
                                              tools=c.ToolPolicy(deny=("shell",))))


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


def test_unsupported_fields_are_refused():
    for fields in ({"permissions": c.PermissionPolicy(sandbox="workspace_write")},
                   {"output_schema": {"type": "object"}}, {"fork": True}, {"extensions": {"x": 1}},
                   {"host_tools": (c.HostTool(name="t", description="d", input_schema={}),)}):
        with pytest.raises(c.SpecRefused):
            OpencodeRuntime().check(c.SessionSpec(cwd="/", **fields))


def test_model_server_keys_redacted_across_rotation(monkeypatch, home):
    from services.cowork_agent.storm.redact import redact

    ms = runtime_module.model_servers
    old, new = "localDemoKeyBefore", "localDemoKeyAfter"
    ms._write([], {ms.key_env("home"): old})
    installed(monkeypatch, home, cases.handshake(hello=True))
    async def run():
        session = await OpencodeRuntime().open(spec(home), ScriptedHost(), session_id="cse_oc")
        try:
            ms._write([], {ms.key_env("home"): new})
            with ms.protected({ms.key_env("home"): old}):
                assert redact(old) == "[redacted]"
            assert redact(old) == "[redacted]"
        finally:
            await session.close()
    asyncio.run(run())
    assert redact(old) == old


def test_a_key_saved_after_open_holds_the_next_message_for_a_fresh_process(monkeypatch, home):
    """The stale-key case: a session opened on one key; the key is saved again
    in Settings; its next message isn't sent to that process."""
    ms = runtime_module.model_servers
    ms._write([], {ms.key_env("home"): "localDemoKeyBefore"})
    fake = installed(monkeypatch, home, cases.handshake(hello=True))

    async def run():
        session = await OpencodeRuntime().open(spec(home), ScriptedHost(), session_id="cse_oc")
        try:
            ms._write([], {ms.key_env("home"): "localDemoKeyAfter"})
            with pytest.raises(c.RuntimeFailure) as caught:
                await session.send(c.UserInput(text="hello"))
            return caught.value
        finally:
            await session.close()
    failure = asyncio.run(run())
    assert (failure.code, failure.retryable) == ("credentials_changed", True)
    prompts = [line for run in fake.invocations() for line in run.get("stdin", [])
               if isinstance(line, dict) and line.get("method") == "session/prompt"]
    assert prompts == []


def test_replacement_prompt_writes_no_role_file(home):
    gate = OpencodeGate()
    try:
        role = c.SystemPrompt(text="inline", mode="replace")
        OpencodeRuntime()._write_session_files(spec(home, system_prompt=role), gate, [], "cse_oc")
        assert not runtime_module.role_file("cse_oc").exists()
    finally:
        asyncio.run(gate.close())


def test_the_role_file_keeps_its_path_across_processes(home):
    # OpenCode keeps instructions as {path, content}: a new path re-sends the whole role mid-conversation.
    session = spec(home, system_prompt=c.SystemPrompt(text="You are a thread."))
    paths = []
    for _process in range(2):
        gate = OpencodeGate()
        try:
            OpencodeRuntime()._write_session_files(session, gate, [], "cse_oc")
            [config] = gate.folder.rglob("opencode.jsonc")
            paths.append(json.loads(config.read_text(encoding="utf-8"))["instructions"])
        finally:
            asyncio.run(gate.close())
    assert paths[0] == paths[1] == [str(runtime_module.role_file("cse_oc"))]
    assert runtime_module.role_file("cse_oc").read_text(encoding="utf-8") == runtime_module.role_text(session)
    assert runtime_module.role_file("cse_other") != runtime_module.role_file("cse_oc")


def test_the_role_file_goes_with_its_session_folder(home):
    from services.cowork_agent.storm.store.recovery import _clear_session_folders
    gate = OpencodeGate()
    try:
        OpencodeRuntime()._write_session_files(spec(home, system_prompt=c.SystemPrompt(text="You are a thread.")),
                                               gate, [], "cse_oc")
    finally:
        asyncio.run(gate.close())
    assert runtime_module.role_file("cse_oc").is_file()
    _clear_session_folders(runtime_module.run_dir(), survivors=[])
    assert not runtime_module.role_file("cse_oc").exists()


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
    fake = installed(monkeypatch, home, [*cases.handshake(hello=False), *DELETED])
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


DELETED = base.call("session/delete", {}, sessionId=base.SID)


def methods(fake):
    return [line["method"] for run in fake.invocations() for line in run.get("stdin", ()) if "method" in line]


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
    failure = refused(monkeypatch, home, [*cases.handshake(servers=listed("failed")), *DELETED], mcp_servers=(COMMS,))
    assert (failure.code, failure.retryable) == ("protocol", True)
    assert failure.message == ("OpenCode can't use the conversation tools on xo_comms (failed); "
                               "XO will retry with backoff")


def test_a_failed_open_deletes_only_a_session_it_created(monkeypatch, home):
    created = [*cases.handshake(servers=listed("failed")), *DELETED]
    resumed = [*base.call("initialize", {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                         "authMethods": [{"id": "opencode-login"}]}),
               {"gate_hello": {}}, {"gate": {"send": {"op": "mcp", "servers": listed("failed")}}},
               *base.call("session/load", {"configOptions": cases.options()}, sessionId=base.SID)]
    for steps, resume, deletes in ((created, None, 1), (resumed, base.SID, 0)):
        fake = installed(monkeypatch, home, steps)

        async def main():
            with pytest.raises(c.RuntimeFailure):
                await OpencodeRuntime().open(spec(home, mcp_servers=(COMMS,), resume=resume), ScriptedHost(), session_id="cse_oc")
        asyncio.run(main())
        assert methods(fake).count("session/delete") == deletes


def test_optional_server_doesnt_gate(monkeypatch, home):
    optional = c.McpServer(name="extra", transport="http", url="http://127.0.0.1:1/mcp")
    installed(monkeypatch, home, cases.handshake(servers=listed("failed", "extra")))
    _, session = opened(home, mcp_servers=(optional,))
    assert session.state == "closed"


def test_pending_comms_waits(monkeypatch, home):
    installed(monkeypatch, home, [*cases.handshake(servers=listed("pending")),
                                  {"gate": {"send": {"op": "mcp", "servers": listed("connected")}}}])
    _, session = opened(home, mcp_servers=(COMMS,))
    assert session.state == "closed"


def test_pending_comms_gives_up(monkeypatch, home):
    monkeypatch.setattr(runtime_module, "COMMS_WAIT_S", 0.3)
    failure = refused(monkeypatch, home, [*cases.handshake(servers=listed("pending")), *DELETED], mcp_servers=(COMMS,))
    assert (failure.code, failure.retryable, "(pending)" in failure.message) == ("protocol", True, True)


def test_refused_when_model_swapped(monkeypatch, home):
    installed(monkeypatch, home, [*cases.handshake(),
                                  *base.call("session/set_config_option", {"configOptions": cases.options()},
                                             configId="model", value="fake/m2"), *DELETED])
    host = ScriptedHost()

    async def main():
        with pytest.raises(c.RuntimeFailure) as raised:
            await OpencodeRuntime().open(spec(home, model="fake/m2"), host, session_id="cse_oc")
        return raised.value
    failure = asyncio.run(main())
    assert (failure.code, failure.message) == ("spec_refused", "OpenCode returned fake/m1 for model fake/m2. Choices: fake/m1, fake/m2")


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


def test_opencode_running_after_open_is_the_picked_model(monkeypatch, home):
    chosen = cases.options(current="fake/m2", efforts=("high", "low"))
    installed(monkeypatch, home, [
        *cases.handshake(configured=cases.options(efforts=("low", "high"))),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="model", value="fake/m2"),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="effort", value="high")])
    _, session = opened(home, model="fake/m2", effort="high")
    assert session.running() == (session.spec.model, session.spec.effort) == ("fake/m2", "high")


def test_a_start_waits_for_the_person_s_own_models_to_load(monkeypatch, home):
    monkeypatch.setattr(runtime_module, "LOAD_WAIT_S", 2)
    early = cases.handshake(configured=cases.options(models=(("opencode/free", "Free"),), current="opencode/free"))
    own = cases.options(efforts=("high", "low"))
    late = [*early, {"sleep": 0.3}, base.update("config_option_update", configOptions=own)]
    for asked in ({"model": "fake/m1"}, {"effort": "high"}):
        installed(monkeypatch, home, [*late, *base.call("session/set_config_option", {"configOptions": own})])
        assert opened(home, **asked)[1].running() == ("fake/m1", "high"), asked
    failure = refused(monkeypatch, home, [*late, *DELETED], model="fake/gone")
    assert (failure.retryable, failure.message) == (True, "OpenCode still doesn't offer fake/gone after 2 s")
    assert refused(monkeypatch, home, [*early, {"exit": 1}], model="fake/m1").code == "process_died"


def test_open_refuses_unlisted_effort(monkeypatch, home):
    chosen = cases.options(current="fake/m2", efforts=("low", "high"))
    installed(monkeypatch, home, [
        *cases.handshake(configured=cases.options(efforts=("low", "high"))),
        *base.call("session/set_config_option", {"configOptions": chosen}, configId="model", value="fake/m2"), *DELETED])
    with pytest.raises(c.RuntimeFailure) as refused:
        opened(home, model="fake/m2", effort="medium")
    assert (refused.value.code, refused.value.message) == ("spec_refused", "fake/m2 offers low, high")


def test_open_refuses_unlisted_effort_on_the_default_model(monkeypatch, home):
    installed(monkeypatch, home, [*cases.handshake(configured=cases.options(efforts=("low", "high"))), *DELETED])
    with pytest.raises(c.RuntimeFailure, match="fake/m1 offers low, high"):
        opened(home, effort="medium")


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
            *(cases.per_model(models) if models else []),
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


def test_models_are_listed_again_for_any_listed_providers_key_and_the_global_config(monkeypatch, home):
    fake = install("opencode", home / "bin", {"runs": [probe_steps()] * 3, "argv": cases.probes()})
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    runtime = OpencodeRuntime()
    own = home / "home" / ".config" / "opencode" / "opencode.jsonc"

    async def main():
        await runtime.models()
        monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-secret")
        await runtime.models()
        own.parent.mkdir(parents=True)
        own.write_text('{"provider": {}}')
        await runtime.models()
        await runtime.models()
    asyncio.run(main())
    assert len([run for run in fake.invocations() if run["argv"] == ["acp"]]) == 3
    assert "DEEPSEEK_API_KEY" in runtime.auth_env and "OPENCODE_API_KEY" in runtime.auth_env


def test_with_no_provider_list_the_secrets_stores_names_are_read(monkeypatch, home):
    (home / "home" / ".cache" / "opencode" / "models.json").unlink()
    monkeypatch.setattr(env_module, "stored_env", lambda: {"MY_PROVIDER_KEY": "k"})
    assert set(OpencodeRuntime().auth_env) == {"MY_PROVIDER_KEY", *env_module.FIXED_ENV}


def test_auth_env_reads_nothing_and_a_store_error_leaves_the_fixed_names(monkeypatch, home):
    (home / "home" / ".cache" / "opencode" / "models.json").unlink()

    def broken():
        raise ValueError("store unreadable")
    monkeypatch.setattr(env_module, "stored_env", broken)
    assert set(OpencodeRuntime().auth_env) == set(env_module.FIXED_ENV)
    monkeypatch.setattr(env_module, "_env_names", lambda path: pytest.fail("auth_env read a file again"))
    assert set(OpencodeRuntime().auth_env) == set(env_module.FIXED_ENV)


def test_a_session_gets_only_the_names_read_at_start(monkeypatch, home):
    runtime = OpencodeRuntime()
    assert "DEEPSEEK_API_KEY" in runtime.auth_env      # in models.json before the first read
    listed = home / "home" / ".cache" / "opencode" / "models.json"
    listed.write_text(json.dumps({**PROVIDERS, "groq": {"env": ["GROQ_API_KEY"]}}))
    asked = []

    def stop(*, names):
        asked.append(set(names))
        raise RuntimeError("stop before spawn")
    monkeypatch.setattr(runtime_module, "base_env", stop)
    monkeypatch.setattr(runtime, "binary", lambda: "opencode")      # CI has no OpenCode installed
    monkeypatch.setattr(runtime, "_current", lambda: asyncio.sleep(0))
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.open(spec(home), ScriptedHost(), session_id="cse_oc"))
    assert asked == [set(runtime.extra_env) | set(runtime.auth_env)] and "GROQ_API_KEY" not in asked[0]


def test_an_auth_error_from_session_new_is_auth_required(monkeypatch, home):
    steps = [*base.call("initialize", {"protocolVersion": 1, "agentCapabilities": {}, "authMethods": [{"id": "opencode-login"}]}),
             *base.refuse("session/new", "authentication required", code=-32000)]
    installed(monkeypatch, home, steps)
    with pytest.raises(c.RuntimeFailure) as failed:
        opened(home)
    assert failed.value.code == "auth_required" and "opencode auth login" in failed.value.message


DEEPSEEK, MIMO = "opencode/deepseek", "opencode/mimo"
TWO = (("opencode/deepseek", "DeepSeek"), ("opencode/mimo", "MiMo"))


def probe_per_model(*, stall=None, current=DEEPSEEK):
    models = cases.options(TWO, current=DEEPSEEK)
    replies = {DEEPSEEK: cases.options(TWO, current=current, efforts=("default", "low", "high", "max")),
               MIMO: cases.options(TWO, current=MIMO)}
    steps = [*base.call("initialize", {"protocolVersion": 1, "authMethods": []}),
             *base.call("session/new", {"sessionId": base.SID, "configOptions": models}, mcpServers=[])]
    for model, reply in replies.items():
        if model == stall:
            steps.append({"sleep": 5})
            break
        steps += base.call("session/set_config_option", {"configOptions": reply}, configId="model", value=model)
    return [*steps, *base.call("session/delete", {}, sessionId=base.SID)]


def models_of(monkeypatch, home, steps, runtime=None):
    fake = install("opencode", home / "bin", scenario(steps, argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    return asyncio.run((runtime or OpencodeRuntime()).models())


def test_probe_does_not_assign_substituted_efforts(monkeypatch, home):
    assert not models_of(monkeypatch, home, probe_per_model(current=MIMO))[0].efforts


def test_probe_reads_efforts_per_model(monkeypatch, home):
    from unittest.mock import patch
    monkeypatch.setenv("OPENCODE_DISABLE_FREE_MODELS", "1")
    ms = runtime_module.model_servers
    with patch.object(ms, "keys", wraps=ms.keys) as keys:
        deepseek, mimo = models_of(monkeypatch, home, probe_per_model())
        keys.assert_called_once()
    assert (deepseek.efforts, deepseek.takes_effort) == (("low", "high", "max"), True)
    assert (mimo.efforts, mimo.takes_effort) == ((), False)


def test_probe_leaves_out_a_model_opencode_lists_but_refuses(monkeypatch, home):
    models = cases.options(TWO, current=DEEPSEEK)
    steps = [*base.call("initialize", {"protocolVersion": 1, "authMethods": []}),
             *base.call("session/new", {"sessionId": base.SID, "configOptions": models}, mcpServers=[]),
             *base.call("session/set_config_option", {"configOptions": cases.options(TWO, current=DEEPSEEK)},
                        configId="model", value=DEEPSEEK),
             *base.refuse("session/set_config_option", f"Invalid params: model not found: {MIMO}", code=-32602),
             *base.call("session/delete", {}, sessionId=base.SID)]
    assert [m.id for m in models_of(monkeypatch, home, steps)] == [DEEPSEEK]


def test_probe_partial_on_timeout(monkeypatch, home):
    monkeypatch.setattr(runtime_module.probe, "MAX_PROBE_S", 1.5)
    runtime = OpencodeRuntime()
    fake = install("opencode", home / "bin", scenario(probe_per_model(stall=MIMO), argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    deepseek, mimo = asyncio.run(runtime.models())
    assert deepseek.efforts == ("low", "high", "max") and (mimo.efforts, mimo.takes_effort) == ((), True)
    assert [m.id for m in asyncio.run(runtime.models())] == [DEEPSEEK, MIMO]
    assert len([run for run in fake.invocations() if run["argv"] == ["acp"]]) == 1


def test_default_follows_model_json(monkeypatch, home):
    state = home / "xdg" / "opencode"
    state.mkdir(parents=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "xdg"))
    fake = install("opencode", home / "bin", scenario(probe_per_model(), argv=cases.probes()))
    monkeypatch.setenv("OPENCODE_CLI_PATH", str(fake.path))
    runtime = OpencodeRuntime()

    def default(model):
        (state / "model.json").write_text(json.dumps({"recent": [{"providerID": "opencode", "modelID": model}]}))
        return [m.id for m in asyncio.run(runtime.models()) if m.is_default]
    assert default("deepseek") == [DEEPSEEK]
    assert default("mimo") == [MIMO]
    assert len([run for run in fake.invocations() if run["argv"] == ["acp"]]) == 1


def test_default_stays_the_probes_when_model_json_names_an_unlisted_model(monkeypatch, home):
    state = home / "xdg" / "opencode"
    state.mkdir(parents=True)
    (state / "model.json").write_text(json.dumps({"recent": [{"providerID": "gone", "modelID": "away"}]}))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "xdg"))
    assert [m.id for m in models_of(monkeypatch, home, probe_per_model()) if m.is_default] == [DEEPSEEK]


def test_default_without_model_json(monkeypatch, home):
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "nothing"))
    assert [m.id for m in models_of(monkeypatch, home, probe_per_model()) if m.is_default] == [DEEPSEEK]


def test_the_feature_list_says_what_opencode_does():
    listed = OpencodeRuntime().features().features
    assert {key: listed[key].support for key in ("env", "strict", "tools.deny", "oneshot", "permission_parking",
                                                 "permissions.sandbox")} == {
        "env": "native", "strict": "native", "tools.deny": "emulated", "oneshot": "native",
        "permission_parking": "unsupported", "permissions.sandbox": "unsupported"}


def test_a_trys_report_names_the_denies_xos_gate_keeps():
    items = [i for i in OpencodeRuntime().check(try_spec("shell", "mcp:github/*")).items if i.enforced_by == "host"]
    assert [(i.feature, i.support, i.mechanism) for i in items] == [
        ("tools.deny", "emulated", "XO's gate refuses mcp:github/*, shell")]
