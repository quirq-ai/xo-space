"""OpenCode has no messaging channels: the empty envelope."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.cli_status import CliStatusError


def build_status_view(_: Any = None) -> dict[str, Any]:
    return {"channels": []}


async def get_channels_status(timeout: float | None = None) -> dict[str, Any]:
    return build_status_view()


__all__ = ["CliStatusError", "build_status_view", "get_channels_status"]
