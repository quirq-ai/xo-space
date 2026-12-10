"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

from typing import Any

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


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    return build_status_view(await available_models(), await local_models.model_fixes())


__all__ = ["build_status_view", "get_models_status"]
