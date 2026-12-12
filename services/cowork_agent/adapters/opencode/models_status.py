"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from services.cowork_agent.adapters.cli_status import CliStatusError
from services.cowork_agent.adapters.contract import ModelInfo, RuntimeFailure
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.runtime import runtime
from services.cowork_agent.registry.agent_registry import get_agent

log = logging.getLogger(__name__)


async def available_models() -> list[ModelInfo]:
    try:
        return await runtime().models()
    except RuntimeFailure as exc:
        log.warning("opencode models: %s (%s)", exc.message, exc.code)
        return []


def build_status_view(models: list[ModelInfo], fixes: dict[str, str | None] | None = None) -> dict[str, Any]:
    fixes = fixes or {}
    prefix = get_agent("opencode").model_prefix
    default = next((m for m in models if m.is_default), models[0] if models else None)
    rows = [_row(f"{prefix}/{m.id}", fixes.get(m.id)) for m in models]
    # A saved local model has a row even when OpenCode's own list leaves it out.
    listed = {m.id for m in models}
    rows += [_row(f"{prefix}/{raw}", fix) for raw, fix in fixes.items() if raw not in listed]
    return {"default": f"{prefix}/{default.id}" if default else None, "models": rows}


def _row(row_id: str, fix: str | None) -> dict[str, str]:
    return {"id": row_id, "status": "error", "fix": fix} if fix else {"id": row_id, "status": "ok"}


async def _read() -> dict[str, Any]:
    return build_status_view(await available_models(), await local_models.model_fixes())


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    reading = asyncio.ensure_future(_read())
    reading.add_done_callback(lambda done: done.cancelled() or done.exception())
    try:
        # a caller that gives up leaves the model list to finish for the next one
        return await asyncio.wait_for(asyncio.shield(reading), timeout)
    except TimeoutError as error:
        raise CliStatusError(f"OpenCode's model list wasn't read within {timeout:g} s", code="timeout") from error


__all__ = ["build_status_view", "get_models_status"]
