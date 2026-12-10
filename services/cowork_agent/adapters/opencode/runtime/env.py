"""The environment of one OpenCode session."""

from __future__ import annotations

import re
from pathlib import Path

from services.cowork_agent.adapters.contract import REVIEWED_BY_HOST, McpServer, SessionSpec

FLAGS = {"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_FLAGS": "-console_watches,-artifacts"}


def server_token(name: str) -> str:
    return "XO_MCP_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def stdio_secret(server: McpServer, key: str) -> str:
    return f"{server_token(server.name)}_{key}"


def secret_env(servers: tuple[McpServer, ...]) -> dict[str, str]:
    env: dict[str, str] = {}
    for server in servers:
        if server.transport == "http":
            if server.bearer_env and server.bearer_env in server.env:
                env[server_token(server.name)] = server.env[server.bearer_env]
        else:
            env.update({stdio_secret(server, key): value for key, value in server.env.items()})
    return env


def _config_location(config_path: Path, isolated: bool) -> dict[str, str]:
    if isolated:
        return {"OPENCODE_CONFIG_DIR": str(config_path.parent), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    return {"OPENCODE_CONFIG": str(config_path)}


def session_env(spec: SessionSpec, *, config_path: Path, isolated: bool, socket: Path) -> dict[str, str]:
    reviewed = spec.permissions.mode in REVIEWED_BY_HOST
    return {
        **_config_location(config_path, isolated),
        "XO_OPENCODE_SOCKET": str(socket),
        "XO_OPENCODE_REVIEW": "1" if reviewed else "0",
        **secret_env(spec.mcp_servers),
        **FLAGS,
    }
