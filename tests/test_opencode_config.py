import json
import stat
from pathlib import Path

import pytest

from services.cowork_agent.adapters.contract import McpServer, PermissionPolicy, RuntimeFailure, SessionSpec, SystemPrompt
from services.cowork_agent.adapters.opencode.runtime import config, env

REVIEWED = ("ask", "accept_edits", "plan", "deny_unasked")
HTTP = McpServer(name="xo-comms", transport="http", url="http://127.0.0.1:9/mcp", bearer_env="TOK",
                 env={"TOK": "s3cret-token"}, terminal_tools=("ask",))
STDIO = McpServer(name="my.tool", transport="stdio", command=("node", "srv.js"), env={"API_KEY": "k-123"})


def spec(mode="ask", **kw):
    return SessionSpec(cwd="/w", permissions=PermissionPolicy(mode=mode), **kw)


def build(s, prompt_file=None):
    return config.session_config(s, plugin=Path("/p/plugin.js"), prompt_file=prompt_file, role=config.role_text(s))


@pytest.mark.parametrize("mode", ["auto", "bypass"])
def test_auto_and_bypass_write_no_rules(mode):
    # OpenCode 2.5.0's --dangerously-skip-permissions is its --auto: the person's own denies still hold
    assert config.permission_rules(mode) == []
    assert "permissions" not in build(spec(mode))


@pytest.mark.parametrize("mode", REVIEWED)
def test_reviewed_modes_ask_first_and_deny_builtins(mode):
    rules = config.permission_rules(mode)
    assert rules[0] == {"action": "*", "resource": "*", "effect": "ask"}
    assert [r["action"] for r in rules[1:]] == list(config.CODE_MODE_BUILTINS)
    assert {r["effect"] for r in rules[1:]} == {"deny"}
    assert build(spec(mode))["permissions"] == rules


def test_mcp_token_only_in_env(tmp_path):
    s = spec(mcp_servers=(HTTP, STDIO))
    cfg = build(s)
    path = config.write_config(tmp_path, cfg, isolated=False)
    text = path.read_text()
    assert "s3cret-token" not in text and "k-123" not in text
    servers = cfg["mcp"]["servers"]
    assert servers["xo-comms"] == {"type": "remote", "url": HTTP.url, "codemode": False,
                                   "headers": {"Authorization": "Bearer {env:XO_MCP_XO_COMMS}"}}
    assert servers["my.tool"]["environment"] == {"API_KEY": "{env:XO_MCP_MY_TOOL_API_KEY}"}
    assert servers["my.tool"]["codemode"] is False and servers["my.tool"]["type"] == "local"
    out = env.session_env(s, config_path=path, isolated=False, socket=tmp_path / "s.sock")
    assert out["XO_MCP_XO_COMMS"] == "s3cret-token" and out["XO_MCP_MY_TOOL_API_KEY"] == "k-123"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_stdio_env_key_is_sanitized_like_the_server_name(tmp_path):
    odd = McpServer(name="my.tool", transport="stdio", command=("node",), env={"api-key.v2": "k"})
    s = spec(mcp_servers=(odd,))
    assert build(s)["mcp"]["servers"]["my.tool"]["environment"] == {"api-key.v2": "{env:XO_MCP_MY_TOOL_API_KEY_V2}"}
    assert env.secret_env(s.mcp_servers) == {"XO_MCP_MY_TOOL_API_KEY_V2": "k"}


def test_two_env_keys_that_map_to_one_variable_are_refused():
    clash = McpServer(name="t", transport="stdio", command=("node",), env={"a-b": "1", "a.b": "2"})
    with pytest.raises(RuntimeFailure, match="both map to the environment variable XO_MCP_T_A_B"):
        env.secret_env((clash,))
    one, two = (McpServer(name=n, transport="stdio", command=("node",), env={k: "1"}) for n, k in (("a", "b_c"), ("a_b", "c")))
    with pytest.raises(RuntimeFailure, match="XO_MCP_A_B_C"):
        env.secret_env((one, two))


def test_env_flags_and_no_db_override(tmp_path):
    out = env.session_env(spec("auto"), config_path=tmp_path / "c", isolated=False, socket=tmp_path / "s")
    assert out["OPENCODE_DISABLE_AUTOUPDATE"] == "1" and out["OPENCODE_FLAGS"] == "-console_watches,-artifacts"
    assert out["XO_OPENCODE_REVIEW"] == "0" and out["XO_OPENCODE_SOCKET"] == str(tmp_path / "s")
    assert "OPENCODE_DB" not in out
    reviewed = env.session_env(spec("ask"), config_path=tmp_path / "c", isolated=False, socket=tmp_path / "s")
    assert reviewed["XO_OPENCODE_REVIEW"] == "1"
    cfg = build(spec())
    assert cfg["update"] == "disable" and cfg["share"] == "disabled" and cfg["plugins"] == ["/p/plugin.js"]


def test_isolated_uses_its_own_config_dir(tmp_path):
    cfg = build(spec())
    path = config.write_config(tmp_path, cfg, isolated=True)
    assert path == tmp_path / "config" / "opencode.jsonc"
    out = env.session_env(spec(), config_path=path, isolated=True, socket=tmp_path / "s")
    assert out["OPENCODE_CONFIG_DIR"] == str(path.parent) and out["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert "OPENCODE_CONFIG" not in out
    shared = config.write_config(tmp_path, cfg, isolated=False)
    assert shared == tmp_path / "opencode.jsonc"
    assert env.session_env(spec(), config_path=shared, isolated=False, socket=tmp_path / "s")["OPENCODE_CONFIG"] == str(shared)


def test_append_and_replace_prompt(tmp_path):
    prompt = tmp_path / "role.md"
    append = build(spec(system_prompt=SystemPrompt(text="Be brief.")), prompt)
    assert append["instructions"] == [str(prompt)] and "agents" not in append
    replaced = build(spec(system_prompt=SystemPrompt(text="Be brief.", mode="replace", ), mcp_servers=(HTTP,)), prompt)
    assert replaced["default_agent"] == "xo" and "instructions" not in replaced
    agent = replaced["agents"]["xo"]
    assert agent["mode"] == "primary" and agent["system"].startswith("Be brief.")
    assert "`ask` on `xo-comms`" in agent["system"]
    assert "instructions" not in build(spec(system_prompt=SystemPrompt(text="x")), None)


def test_notes_without_a_role_prompt_still_reach_instructions(tmp_path):
    prompt = tmp_path / "role.md"
    comms = build(spec(mcp_servers=(HTTP,)), prompt)
    assert comms["instructions"] == [str(prompt)]
    assert "`ask` on `xo-comms`" in config.role_text(spec(mcp_servers=(HTTP,)))
    coordinator = build(spec(orchestration="coordinator"), prompt)
    assert coordinator["instructions"] == [str(prompt)]
    assert config.role_text(spec(orchestration="coordinator")) == config.COORDINATOR_ADDENDUM


def test_role_text_adds_coordinator_and_subagent_notes():
    text = config.role_text(spec(system_prompt=SystemPrompt(text="Role."), orchestration="coordinator",
                                 mcp_servers=(HTTP, STDIO)))
    assert text.startswith("Role.\n\n" + config.COORDINATOR_ADDENDUM)
    assert "only you talk through `xo-comms`" in text and "my.tool" not in text
    # the role prompt, not this note, says what follows each call; coordinators keep only the hand-off's own ack
    assert "whole ending" not in text
    assert text.index(config.HANDOFF_NOTE) > text.index("doesn't end the turn by itself")
    thread = config.role_text(spec(system_prompt=SystemPrompt(text="Role."), mcp_servers=(HTTP,)))
    assert "whole ending" not in thread and config.HANDOFF_NOTE not in thread


def test_paths_with_spaces_and_unicode(tmp_path):
    folder = tmp_path / "my dir é"
    cfg = config.session_config(spec(), plugin=Path("/p q/plügin.js"), prompt_file=folder / "role é.md", role="")
    path = config.write_config(folder, cfg, isolated=True)
    assert json.loads(path.read_text(encoding="utf-8"))["plugins"] == ["/p q/plügin.js"]
    out = env.session_env(spec(), config_path=path, isolated=True, socket=folder / "s é.sock")
    assert out["XO_OPENCODE_SOCKET"] == str(folder / "s é.sock")
