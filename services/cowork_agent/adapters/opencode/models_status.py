"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

import asyncio
from typing import Any

from services.cowork_agent.adapters.cli_status import CliStatusError
from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.models import available_models, model_id, prefixed


def build_status_view(models: list[ModelInfo], fixes: dict[str, str | None] | None = None) -> dict[str, Any]:
    fixes = fixes or {}
    default = next((m for m in models if m.is_default), models[0] if models else None)
    rows = [_row(model_id(m), fixes.get(m.id)) for m in models]
    # A saved local model has a row even when OpenCode's own list leaves it out.
    listed = {m.id for m in models}
    rows += [_row(prefixed(raw), fix) for raw, fix in fixes.items() if raw not in listed]
    return {"default": model_id(default) if default else None, "models": rows}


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
