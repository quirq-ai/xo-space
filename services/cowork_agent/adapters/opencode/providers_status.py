"""OpenCode's providers-status: the OpenCode account tile and one tile per saved local server."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.lifecycle import account, landed
from services.cowork_agent.providers_status_lib import _leaf_enabled, _read_xo_models

_AGENT = "opencode"


async def get_providers_status() -> dict[str, Any]:
    oauth: dict[str, dict] = {}
    if _leaf_enabled(_read_xo_models(_AGENT), "oauth", _AGENT):
        oauth[_AGENT] = {"connected": landed(), "label": account()}
    tiles = {name: {"connected": fix is None, "label": name.removeprefix("xo-")}
             for name, fix in (await local_models.fixes()).items()}
    return {"agent": _AGENT, "oauth": oauth, "api_keys": tiles}


__all__ = ["get_providers_status"]
