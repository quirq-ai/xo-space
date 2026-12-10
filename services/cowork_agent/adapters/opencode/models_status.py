"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.cli_status import CliStatusError
from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.adapters.opencode.models import available_models, model_id


def build_status_view(models: list[ModelInfo]) -> dict[str, Any]:
    default = next((m for m in models if m.is_default), models[0] if models else None)
    return {"default": model_id(default) if default else None,
            "models": [{"id": model_id(m), "status": "ok"} for m in models]}


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    return build_status_view(await available_models())


__all__ = ["CliStatusError", "build_status_view", "get_models_status"]
