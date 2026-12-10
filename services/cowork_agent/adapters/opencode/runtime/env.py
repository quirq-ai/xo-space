"""The environment of one OpenCode session."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from services.cowork_agent.adapters.contract import REVIEWED_BY_HOST, McpServer, RuntimeFailure, SessionSpec
from services.cowork_agent.adapters.env_whitelist import stored_env
from services.cowork_agent.adapters.kept_check import stamp

FLAGS = {"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_FLAGS": "-console_watches,-artifacts"}
OWN_ENV = ("OPENCODE_API_KEY", "OPENCODE_PASSWORD")
FIXED_ENV = ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", *OWN_ENV)
_listed: tuple[tuple, frozenset[str] | None] | None = None
_names: tuple[str, ...] | None = None


def provider_list() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache").expanduser() / "opencode" / "models.json"


def _env_names(path: Path) -> frozenset[str] | None:
    try:
        providers = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(providers, dict):
        return None
    lists = (provider.get("env") for provider in providers.values() if isinstance(provider, dict))
    return frozenset(name for names in lists if isinstance(names, list) for name in names
                     if isinstance(name, str) and name)


def provider_env() -> tuple[str, ...]:
    # file IO: the variables OpenCode's provider list takes keys from, else the secrets store's
    global _listed
    path = provider_list()
    key = stamp([path])
    listed = _listed
    if listed is None or listed[0] != key:
        listed = _listed = key, _env_names(path)
    try:
        found = stored_env() if listed[1] is None else listed[1]
    except Exception:
        found = ()          # an unreadable store leaves the fixed names
    return tuple(sorted({*FIXED_ENV, *found}))


def known_env() -> tuple[str, ...]:
    # worked out once, at the engine's feature read at start: a session gets only the names its redactor watches
    global _names
    if _names is None:
        _names = provider_env()
    return _names


def server_token(name: str) -> str:
    return "XO_MCP_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def stdio_secret(server: McpServer, key: str) -> str:
    return f"{server_token(server.name)}_{re.sub(r'[^A-Za-z0-9]', '_', key).upper()}"


def secret_env(servers: tuple[McpServer, ...]) -> dict[str, str]:
    env: dict[str, str] = {}
    owners: dict[str, str] = {}

    def add(name: str, value: str, owner: str) -> None:
        if name in owners:
            raise RuntimeFailure("spec_refused", f"MCP server settings {owners[name]} and {owner} both map to the "
                                 f"environment variable {name}. Rename one of them.")
        owners[name], env[name] = owner, value
    for server in servers:
        if server.transport == "http":
            if server.bearer_env and server.bearer_env in server.env:
                add(server_token(server.name), server.env[server.bearer_env], f"{server.name} (bearer)")
        else:
            for key, value in server.env.items():
                add(stdio_secret(server, key), value, f"{server.name}/{key}")
    return env


def config_location(config_path: Path, isolated: bool) -> dict[str, str]:
    if isolated:
        return {"OPENCODE_CONFIG_DIR": str(config_path.parent), "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    return {"OPENCODE_CONFIG": str(config_path)}


def session_env(spec: SessionSpec, *, config_path: Path, isolated: bool, socket: Path) -> dict[str, str]:
    reviewed = spec.permissions.mode in REVIEWED_BY_HOST
    return {
        **config_location(config_path, isolated),
        "XO_OPENCODE_SOCKET": str(socket),
        "XO_OPENCODE_REVIEW": "1" if reviewed else "0",
        **secret_env(spec.mcp_servers),
        **FLAGS,
    }
