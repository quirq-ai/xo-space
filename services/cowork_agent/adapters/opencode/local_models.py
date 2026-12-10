"""Saved local servers as a session sees them: the provider config, which are up, which model runs where."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from services.cowork_agent.adapters.opencode import model_servers

PACKAGE = "@opencode/ai/providers/openai-compatible"
UP_TIMEOUT_S = 1.5      # a loopback answer is quick; a slow one is as good as down
OUTPUT_CAP = 8192
DISCOVERED = {"ollama": 11434, "lmstudio": 1234, "vllm": 8000}      # the ports OpenCode's own discovery looks at
MISSING = "{title} no longer lists {model}. Load it in {title} again, or connect the server again to update its models."
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _model(entry: dict) -> dict:
    window = entry["window"]
    limit = {"limit": {"context": window, "output": min(OUTPUT_CAP, window // 4)}} if window else {}
    return {"name": entry["id"], **limit, "capabilities": {"tools": True}}


def provider(server: dict) -> dict:
    settings = {"baseURL": server["base_url"]}
    if server["has_key"]:
        settings["apiKey"] = "{env:%s}" % model_servers.key_env(server["name"])
    return {"name": server["title"], "package": PACKAGE, "settings": settings,
            "models": {m["id"]: _model(m) for m in server["models"]}}


def provider_id(model: str | None) -> str:
    return (model or "").split("/", 1)[0]


def owner(model: str | None, servers: list[dict]) -> dict | None:
    return next((s for s in servers if s["provider_id"] == provider_id(model)), None)


async def server_fixes(server: dict, key_values: dict[str, str], models: list[str] | None = None) -> dict[str, str | None]:
    # A server-level fix (down, key refused) lands on every model; a model the server no longer lists gets its own.
    wanted = models if models is not None else [m["id"] for m in server["models"]]
    key = key_values.get(model_servers.key_env(server["name"]))
    try:
        async with asyncio.timeout(UP_TIMEOUT_S):
            fix, listed = await model_servers.listing(server["base_url"], key, server["title"], UP_TIMEOUT_S)
    except TimeoutError:
        fix, listed = model_servers.UNREACHABLE.format(title=server["title"], base_url=server["base_url"]), set()
    except model_servers.ModelServerError as error:
        fix, listed = error.message, set()
    return {m: fix or (None if m in listed else MISSING.format(title=server["title"], model=m)) for m in wanted}


async def _states() -> list[tuple[dict, dict[str, str | None]]]:
    servers, key_values = await asyncio.gather(asyncio.to_thread(model_servers.saved), asyncio.to_thread(model_servers.keys))
    return list(zip(servers, await asyncio.gather(*(server_fixes(s, key_values) for s in servers))))


async def model_fixes() -> dict[str, str | None]:
    return {f"{s['provider_id']}/{m}": fix for s, by_model in await _states() for m, fix in by_model.items()}


async def fixes() -> dict[str, str | None]:
    return {s["provider_id"]: next((fix for fix in by_model.values() if fix), None) for s, by_model in await _states()}


async def fix_for(model: str | None) -> str | None:
    server = owner(model, await asyncio.to_thread(model_servers.saved))
    if not server:
        return None
    name = (model or "").partition("/")[2]
    return (await server_fixes(server, await asyncio.to_thread(model_servers.keys), [name]))[name]


def discovered_twin(model: str, servers: list[dict]) -> bool:
    # A model OpenCode found on its own at a known kind's port, when XO has that server saved too.
    port = DISCOVERED.get(provider_id(model))
    return port is not None and any(urlsplit(s["base_url"]).port == port and urlsplit(s["base_url"]).hostname in LOOPBACK
                                    for s in servers)
