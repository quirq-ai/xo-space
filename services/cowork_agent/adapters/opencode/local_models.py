"""Saved local servers as a session sees them: the provider config, which are up, which model runs where."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from services.cowork_agent.adapters.opencode import model_servers

PACKAGE = "@opencode/ai/providers/openai-compatible"
UP_TIMEOUT_S = 1.5      # a loopback answer is quick; a slow one is as good as down
DISCOVERED = {"ollama": 11434, "lmstudio": 1234, "vllm": 8000}      # the ports OpenCode's own discovery looks at


def provider(server: dict) -> dict:
    options = {"baseURL": server["base_url"]}
    if server["has_key"]:
        options["apiKey"] = "{env:%s}" % server["key_env"]
    models = {m["id"]: {"name": m["id"], **({"limit": {"context": m["window"]}} if m["window"] else {})}
              for m in server["models"]}
    return {"npm": PACKAGE, "name": server["title"], "options": options, "models": models}


def owner(model: str | None, servers: list[dict]) -> dict | None:
    prefix = (model or "").split("/", 1)[0]
    return next((s for s in servers if s["provider_id"] == prefix), None)


async def fix(server: dict) -> str | None:
    try:
        async with asyncio.timeout(UP_TIMEOUT_S):
            found = await model_servers.check(server["base_url"], model_servers.keys().get(server["key_env"]))
    except TimeoutError:
        return model_servers.UNREACHABLE.format(title=server["title"], base_url=server["base_url"])
    # a server that is down can't be told apart, so check() calls it generic: name it as it was saved
    return found["fix"] and found["fix"].replace(model_servers.TITLES["other"], server["title"])


async def fix_for(model: str | None) -> str | None:
    server = owner(model, await asyncio.to_thread(model_servers.saved))
    return await fix(server) if server else None


def discovered_twin(model: str, servers: list[dict]) -> bool:
    port = DISCOVERED.get(model.split("/", 1)[0])
    return port is not None and any(urlsplit(s["base_url"]).port == port for s in servers)
