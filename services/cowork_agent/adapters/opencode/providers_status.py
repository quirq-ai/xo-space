"""OpenCode's providers-status: the OpenCode account tile; local model servers get their own tiles elsewhere."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.opencode.lifecycle import account, landed
from services.cowork_agent.providers_status_lib import _leaf_enabled, _read_xo_models

_AGENT = "opencode"


async def get_providers_status() -> dict[str, Any]:
    oauth: dict[str, dict] = {}
    if _leaf_enabled(_read_xo_models(_AGENT), "oauth", _AGENT):
        oauth[_AGENT] = {"connected": landed(), "label": account()}
    return {"agent": _AGENT, "oauth": oauth, "api_keys": {}}


__all__ = ["get_providers_status"]
