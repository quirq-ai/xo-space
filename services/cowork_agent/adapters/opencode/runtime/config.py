"""The per-session OpenCode config: plugin, rules, MCP servers, instructions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from services.cowork_agent.adapters.contract import McpServer, SessionSpec
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.runtime import permissions
from services.cowork_agent.adapters.opencode.runtime.env import server_token, stdio_secret
from services.storage.atomic_write import write_text_durable

AGENT_NAME = "xo"
COORDINATOR_ADDENDUM = ("You can't change files: XO denies edits and any command that writes. Read code yourself "
                        "with read-only shell commands (rg, sed -n, git log, git show); for wide reading you may use "
                        "sub-agents. Never guess.")
TERMINAL_NOTE = ("End every turn with one of the calls your instructions above name for ending a turn (such as "
                 "{tools}, or a call that hands the work on) as your last call, and say nothing after it. One "
                 "such call is the whole ending: after a hand-off, don't add a chat message too. Calling one "
                 "doesn't end the turn by itself: a status or checklist update before or during the work is not "
                 "the end, so carry on with the work in the same turn. Only once the task is done, or there is "
                 "nothing to do, make that last call and stop.")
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


def _prompt(spec: SessionSpec, prompt_file: Path | None) -> dict[str, Any]:
    text = role_text(spec)
    if not text:
        return {}
    if spec.system_prompt and spec.system_prompt.mode == "replace":
        return {"agents": {AGENT_NAME: {"mode": "primary", "system": text}}, "default_agent": AGENT_NAME}
    return {"instructions": [str(prompt_file)]} if prompt_file else {}


def session_config(spec: SessionSpec, *, plugin: Path | None, prompt_file: Path | None, servers=()) -> dict[str, Any]:
    config: dict[str, Any] = {"update": "disable", "share": "disabled"}
    if plugin:
        config["plugins"] = [str(plugin)]
    rules = permissions.rules(spec.permissions.mode)
    if rules:
        config["permissions"] = rules
    config["mcp"] = {"servers": {s.name: _mcp_entry(s) for s in spec.mcp_servers}}
    if servers:
        config["providers"] = {s["provider_id"]: local_models.provider(s) for s in servers}
    return config | _prompt(spec, prompt_file)


def write_config(folder: Path, config: dict[str, Any], *, isolated: bool) -> Path:
    path = folder / "config" / "opencode.jsonc" if isolated else folder / "opencode.jsonc"
    write_text_durable(path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return path
