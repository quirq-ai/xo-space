"""OpenCode's models-status view: every model its probe lists is usable, and none listed is not a sign-out."""

from __future__ import annotations

import asyncio
from typing import Any

from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.adapters.opencode import local_models, model_servers
from services.cowork_agent.adapters.opencode.models import available_models, model_id


def build_status_view(models: list[ModelInfo], down: dict[str, str] | None = None) -> dict[str, Any]:
    default = next((m for m in models if m.is_default), models[0] if models else None)
    return {"default": model_id(default) if default else None,
            "models": [_row(m, (down or {}).get(m.id.split("/", 1)[0])) for m in models]}


def _row(model: ModelInfo, fix: str | None) -> dict[str, str]:
    return {"id": model_id(model), "status": "error", "fix": fix} if fix else {"id": model_id(model), "status": "ok"}


async def get_models_status(timeout: float | None = None) -> dict[str, Any]:
    models = await available_models()
    servers = await asyncio.to_thread(model_servers.saved)
    fixes = await asyncio.gather(*(local_models.fix(s) for s in servers))
    return build_status_view(models, {s["provider_id"]: fix for s, fix in zip(servers, fixes) if fix})


__all__ = ["build_status_view", "get_models_status"]
