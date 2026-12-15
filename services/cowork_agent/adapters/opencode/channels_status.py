"""OpenCode has no messaging channels: the empty envelope."""

from __future__ import annotations

from typing import Any


async def get_channels_status(timeout: float | None = None) -> dict[str, Any]:
    return {"channels": []}


__all__ = ["get_channels_status"]
