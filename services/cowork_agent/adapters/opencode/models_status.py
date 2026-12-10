"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.models import available_models, model_id


def build_status_view(models: list[ModelInfo], fixes: dict[str, str | None] | None = None) -> dict[str, Any]:
    default = next((m for m in models if m.is_default), models[0] if models else None)
    return {"default": model_id(default) if default else None, "models": [_row(m, fixes or {}) for m in models]}


def _row(model: ModelInfo, fixes: dict[str, str | None]) -> dict[str, str]:
    fix = fixes.get(local_models.provider_id(model.id))
    return {"id": model_id(model), "status": "error", "fix": fix} if fix else {"id": model_id(model), "status": "ok"}


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    return build_status_view(await available_models(), await local_models.fixes())


__all__ = ["build_status_view", "get_models_status"]
