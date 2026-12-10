"""Saved local servers as a session sees them: the provider config, which are up, which model runs where."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from services.cowork_agent.adapters.opencode import model_servers

PACKAGE = "@opencode/ai/providers/openai-compatible"
UP_TIMEOUT_S = 1.5      # a loopback answer is quick; a slow one is as good as down
OUTPUT_CAP = 8192
DISCOVERED = {"ollama": 11434, "lmstudio": 1234, "vllm": 8000}      # the ports OpenCode's own discovery looks at
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _model(entry: dict) -> dict:
    window = entry["window"]
    limit = {"limit": {"context": window, "output": min(OUTPUT_CAP, window // 4)}} if window else {}
    return {"name": entry["id"], **limit, "capabilities": {"tools": True}}


def provider(server: dict) -> dict:
    settings = {"baseURL": server["base_url"]}
    if server["has_key"]:
        settings["apiKey"] = "{env:%s}" % server["key_env"]
    return {"name": server["title"], "package": PACKAGE, "settings": settings,
            "models": {m["id"]: _model(m) for m in server["models"]}}


def provider_id(model: str | None) -> str:
    return (model or "").split("/", 1)[0]


def owner(model: str | None, servers: list[dict]) -> dict | None:
    return next((s for s in servers if s["provider_id"] == provider_id(model)), None)


async def fix(server: dict) -> str | None:
    try:
        async with asyncio.timeout(UP_TIMEOUT_S):
            return await model_servers.listing_fix(server["base_url"], model_servers.keys().get(server["key_env"]),
                                                   server["title"], UP_TIMEOUT_S)
    except TimeoutError:
        return model_servers.UNREACHABLE.format(title=server["title"], base_url=server["base_url"])
    except model_servers.ModelServerError as error:
        return error.message


async def fixes() -> dict[str, str | None]:
    servers = await asyncio.to_thread(model_servers.saved)
    return dict(zip((s["provider_id"] for s in servers), await asyncio.gather(*(fix(s) for s in servers))))


async def fix_for(model: str | None) -> str | None:
    server = owner(model, await asyncio.to_thread(model_servers.saved))
    return await fix(server) if server else None


def discovered_twin(model: str, servers: list[dict]) -> bool:
    port = DISCOVERED.get(provider_id(model))
    return port is not None and any(urlsplit(s["base_url"]).port == port and urlsplit(s["base_url"]).hostname in LOOPBACK
                                    for s in servers)
