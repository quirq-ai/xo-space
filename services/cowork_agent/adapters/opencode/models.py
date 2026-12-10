"""OpenCode's model ids for its status (``models_status``); ``/api/models`` rows come from the core row builder."""

from __future__ import annotations

import logging

from services.cowork_agent.adapters.contract import ModelInfo, RuntimeFailure
from services.cowork_agent.adapters.opencode.runtime import runtime
from services.cowork_agent.registry.agent_registry import get_agent

log = logging.getLogger(__name__)

AGENT = "opencode"


def prefixed(raw_id: str) -> str:
    return f"{get_agent(AGENT).model_prefix}/{raw_id}"


def model_id(model: ModelInfo) -> str:
    return prefixed(model.id)


async def available_models() -> list[ModelInfo]:
    try:
        return await runtime().models()
    except RuntimeFailure as exc:
        log.warning("opencode models: %s (%s)", exc.message, exc.code)
        return []
