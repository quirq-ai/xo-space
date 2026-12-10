"""OpenCode's providers-status: the OpenCode account tile; local model servers get their own tiles elsewhere."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.opencode.lifecycle import account, landed

_AGENT = "opencode"


async def get_providers_status() -> dict[str, Any]:
    return {"agent": _AGENT, "oauth": {_AGENT: {"connected": landed(), "label": account()}}, "api_keys": {}}


__all__ = ["get_providers_status"]
