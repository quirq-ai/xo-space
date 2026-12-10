"""A catalog as rows, the one builder for every reader: ``/api/models`` (``http_rows``), a runtime's models
route (``runtime_rows``, an alias inside its model's row) and comms' ``list_models`` (``agent_rows``)."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.registry.agent_registry import get_agent
from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs

log = logging.getLogger(__name__)

#: The models feature's behaviour of a runtime whose default is the model it ran last.
LAST_USED = "default_is_last_used"


def last_used(runtime: c.Runtime | None) -> bool:
    chosen = runtime.features().features.get("models") if runtime is not None else None
    return getattr(chosen, "behaviour", None) == LAST_USED


def http_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """``/api/models``' rows, in the shape it has always served."""
    manifest = get_agent(catalog.agent)
    offered = {m.id for m in catalog.offered()}
    return [{
        "id": f"{manifest.model_prefix}/{m.id}",
        "name": m.name or m.id,
        "provider_id": catalog.agent,
        "capabilities": dict(manifest.model_capabilities),
        "pricing": {"prompt": 0, "completion": 0},
        "metadata": {"model": m.id, "efforts": list(m.efforts),
                     "effort_options": [dataclasses.asdict(o) for o in m.effort_options],
                     "offered": m.id in offered, "default": m.is_default,
                     **({"via": m.source, "local": True} if m.source else {})},
    } for m in catalog.models]


def http_models(agent: str, runtime: c.Runtime, catalogs: Catalogs) -> list[dict[str, Any]]:
    """``/api/models`` for an agent with a runtime. The route is a plain ``def`` on a worker thread, so the read
    gets its own loop; a CLI that can't answer lists nothing (logged)."""
    try:
        catalog = asyncio.run(catalogs.read(runtime, agent))
    except c.RuntimeFailure as exc:
        log.warning("%s models: %s (%s)", agent, exc.message, exc.code)
        return []
    return http_rows(catalog)


def runtime_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """Every model the runtime lists, each with ``offered``; its ``aliases`` (old ids -> the effort each implies)
    stay inside its row."""
    offered = {m.id for m in catalog.offered()}
    return [{**dataclasses.asdict(m), "offered": m.id in offered} for m in catalog.models]


def agent_rows(catalog: Catalog) -> list[dict[str, Any]]:
    """The models an agent chooses from (``Catalog.offered``), each with the efforts it takes."""
    rows = []
    for m in catalog.offered():
        efforts = m.effort_options if m.takes_effort else ()
        rows.append({"id": m.id, "name": m.name, "description": m.description, "is_default": m.is_default,
                     "default_effort": m.default_effort if m.takes_effort else None,
                     "efforts": [dataclasses.asdict(o) for o in efforts]})
    return rows
