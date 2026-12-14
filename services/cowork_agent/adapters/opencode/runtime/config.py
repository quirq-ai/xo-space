"""The per-session OpenCode config: plugin, rules, MCP servers, instructions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from services.cowork_agent.adapters.contract import REVIEWED_BY_HOST, McpServer, SessionSpec
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.runtime.env import FLAGS, known_env, server_token, stdio_secret

AGENT_NAME = "xo"
GLOBAL_FILES = ("config.json", "opencode.json", "opencode.jsonc")
COORDINATOR_ADDENDUM = ("You can't change files: XO denies edits and any command that writes. Read code yourself "
                        "with read-only shell commands (rg, sed -n, git log, git show); for wide reading you may use "
                        "sub-agents. Never guess.")
TERMINAL_NOTE = ("End every turn with one of the calls your instructions above name for ending a turn (such as "
                 "{tools}, or a call that hands the work on) as your last call, and say nothing after it. Calling "
                 "one doesn't end the turn by itself: a status or checklist update before or during the work is "
                 "not the end, so carry on with the work in the same turn. Only once the task is done, or there is "
                 "nothing to do, make that last call and stop.")
#: For coordinators only: the hand-offs that already post their own line in the chat.
HANDOFF_NOTE = ("A hand-off that posts its own line in the chat (create_task's project_ack, forward_to_project's ack) "
                "needs no chat message after it.")
SUBAGENT_NOTE = ("Sub-agents you start get these same instructions and tools, but only you talk through {servers}. "
                 "Tell each sub-agent in its task that it is a sub-agent: it never calls a {servers} tool, and "
                 "reports back to you in its final message. If your task says you are a sub-agent, that is you: "
                 "ignore the turn endings above, never call a {servers} tool, and end with your report.")


def role_text(spec: SessionSpec) -> str:
    parts = [spec.system_prompt.text] if spec.system_prompt and spec.system_prompt.text else []
    if spec.orchestration == "coordinator":
        parts.append(COORDINATOR_ADDENDUM)
    terminal = [f"`{t}` on `{s.name}`" for s in spec.mcp_servers for t in s.terminal_tools]
    if terminal:
        parts.append(TERMINAL_NOTE.format(tools=", ".join(terminal)))
        if spec.orchestration == "coordinator":
            parts.append(HANDOFF_NOTE)
    comms = [f"`{s.name}`" for s in spec.mcp_servers if s.terminal_tools]
    if comms:
        parts.append(SUBAGENT_NOTE.format(servers=" or ".join(comms)))
    return "\n\n".join(parts)


def _mcp_entry(server: McpServer) -> dict[str, Any]:
    if server.transport == "http":
        entry: dict[str, Any] = {"type": "remote", "url": server.url}
        if server.bearer_env:
            entry["headers"] = {"Authorization": f"Bearer {{env:{server_token(server.name)}}}"}
    else:
        entry = {"type": "local", "command": list(server.command)}
        if server.env:
            entry["environment"] = {key: f"{{env:{stdio_secret(server, key)}}}" for key in server.env}
    return entry | {"codemode": False}


def global_files() -> list[Path]:
    # the person's own config, which OpenCode reads under the one XO writes for a probe
    folder = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "opencode"
    return [folder / name for name in GLOBAL_FILES]


CODE_MODE_BUILTINS = ("automation_*", "opencode_session_move", "opencode_worktree_*", "generate_image",
                      "generate_video", "classify")


def permission_rules(mode: str) -> list[dict[str, str]]:
    if mode not in REVIEWED_BY_HOST:
        return []
    ask = {"action": "*", "resource": "*", "effect": "ask"}
    return [ask] + [{"action": name, "resource": "*", "effect": "deny"} for name in CODE_MODE_BUILTINS]


def _prompt(spec: SessionSpec, role: str, prompt_file: Path | None) -> dict[str, Any]:
    if not role:
        return {}
    if spec.system_prompt and spec.system_prompt.mode == "replace":
        return {"agents": {AGENT_NAME: {"mode": "primary", "system": role}}, "default_agent": AGENT_NAME}
    return {"instructions": [str(prompt_file)]} if prompt_file else {}


def session_config(spec: SessionSpec, *, plugin: Path | None, prompt_file: Path | None, role: str,
                   servers=()) -> dict[str, Any]:
    config: dict[str, Any] = {"update": "disable", "share": "disabled"}
    if plugin:
        config["plugins"] = [str(plugin)]
    rules = permission_rules(spec.permissions.mode)
    if rules:
        config["permissions"] = rules
    config["mcp"] = {"servers": {s.name: _mcp_entry(s) for s in spec.mcp_servers}}
    if servers:
        config["providers"] = {s["provider_id"]: local_models.provider(s) for s in servers}
    return config | _prompt(spec, role, prompt_file)


def write_config(folder: Path, config: dict[str, Any], *, isolated: bool) -> Path:
    path = folder / "config" / "opencode.jsonc" if isolated else folder / "opencode.jsonc"
    path.parent.mkdir(parents=True, exist_ok=True)
    # a throwaway in a folder of its own: written once, read by one process, so never fsync'd
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w",
                   encoding="utf-8") as handle:
        handle.write(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return path


DENY_ALL = [{"action": "*", "resource": "*", "effect": "deny"}]


def standalone_config(servers) -> dict[str, Any]:
    config: dict[str, Any] = {"update": "disable", "share": "disabled", "permissions": DENY_ALL,
                              "mcp": {"servers": {}}}
    if servers:
        config["providers"] = {s["provider_id"]: local_models.provider(s) for s in servers}
    return config


def standalone_env(folder: Path, servers=()) -> dict[str, str]:
    # a --standalone OpenCode that reads only XO's deny-all config in `folder`; logins and models from the real data and cache
    home = Path.home()
    real = {"XDG_DATA_HOME": os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share"),
            "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME") or str(home / ".cache")}
    for name in ("home", "state"):
        (folder / name).mkdir()
    write_config(folder / "config" / "opencode", standalone_config(servers), isolated=False)     # $XDG_CONFIG_HOME/opencode
    return {**base_env(names=known_env()), **FLAGS, **real, "HOME": str(folder / "home"),
            "XDG_CONFIG_HOME": str(folder / "config"), "XDG_STATE_HOME": str(folder / "state"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
