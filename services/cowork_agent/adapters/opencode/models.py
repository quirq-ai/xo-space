"""OpenCode's model listing (`/api/models`), from its login-free probe."""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from services.cowork_agent.adapters.contract import ModelInfo, RuntimeFailure
from services.cowork_agent.adapters.opencode import local_models, model_servers
from services.cowork_agent.adapters.opencode.runtime import runtime
from services.cowork_agent.registry.agent_registry import get_agent
from services.cowork_agent.storm.engine.catalog import Catalog

log = logging.getLogger(__name__)

AGENT = "opencode"


def prefixed(raw_id: str) -> str:
    return f"{get_agent(AGENT).model_prefix}/{raw_id}"


def model_id(model: ModelInfo) -> str:
    return prefixed(model.id)


def model_rows(models: list[ModelInfo]) -> list[dict]:
    manifest = get_agent(AGENT)
    catalog = Catalog.of(AGENT, models)
    offered = {o.id for o in catalog.offered()}
    servers = model_servers.saved()
    return [{
        "id": f"{manifest.model_prefix}/{m.id}",
        "name": m.name or m.id,
        "provider_id": AGENT,
        "capabilities": dict(manifest.model_capabilities),
        "pricing": {"prompt": 0, "completion": 0},
        "metadata": {"model": m.id, "efforts": list(m.efforts), "effort_options": [dataclasses.asdict(o) for o in m.effort_options],
                     "offered": m.id in offered, "default": m.is_default, **_local(m, servers)},
    } for m in catalog.models]


def _local(model: ModelInfo, servers: list[dict]) -> dict:
    server = local_models.owner(model.id, servers)
    return {"via": server["title"], "local": True} if server else {}


async def available_models() -> list[ModelInfo]:
    try:
        return await runtime().models()
    except RuntimeFailure as exc:
        log.warning("opencode models: %s (%s)", exc.message, exc.code)
        return []


def list_models() -> list[dict]:
    # The route is a plain def run in a worker thread, so the coroutine gets its own loop here.
    return model_rows(asyncio.run(available_models()))


__all__ = ["list_models"]
