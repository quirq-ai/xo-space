"""Grok's model list: a short-lived ACP session with no MCP servers and no prompt, deleted again."""

from __future__ import annotations

import asyncio
import contextlib

from services.cowork_agent.acp.transport import AcpConnection
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.grok_build.lifecycle import AUTH_ENV, EXTRA_ENV
from utils.commands import spawn_stream

TIMEOUT_S = 30
DELETE_TIMEOUT_S = 5
FAILED = "Couldn't list Grok's models"


async def _refuse(method, params):
    raise NotImplementedError(method)


def models_from(result: dict) -> list[c.ModelInfo]:
    listed = (result.get("models") or {}) if isinstance(result, dict) else {}
    current = listed.get("currentModelId")
    found = []
    for entry in listed.get("availableModels") or ():
        if not isinstance(entry, dict) or not isinstance(entry.get("modelId"), str):
            continue
        meta = entry.get("_meta") if isinstance(entry.get("_meta"), dict) else {}
        # session/new lists reasoningEfforts highest first (live, grok 4.7: xhigh, high, medium, low); the contract is lowest first.
        rows = [r for r in meta.get("reasoningEfforts") or () if isinstance(r, dict) and isinstance(r.get("value"), str)][::-1]
        found.append(c.ModelInfo(
            id=entry["modelId"], name=entry.get("name"), description=entry.get("description"),
            effort_options=tuple(c.EffortOption(id=r["value"], label=r.get("label") or r["value"],
                                                description=r.get("description")) for r in rows),
            default_effort=next((r["value"] for r in rows if r.get("default") is True), None),
            takes_effort=meta.get("supportsReasoningEffort") is True,
            is_default=entry["modelId"] == current))
    return found


async def models(binary: str, *, cwd: str) -> list[c.ModelInfo]:
    env = await asyncio.to_thread(base_env, names=EXTRA_ENV + AUTH_ENV)
    opened: dict = {}
    rpc = None
    try:
        process = await spawn_stream([binary, "agent", "--no-leader", "stdio"], cwd=cwd, env=env,
                                     label="grok models probe")
        rpc = AcpConnection(process, on_update=lambda method, params: None, on_request=_refuse)
        async with asyncio.timeout(TIMEOUT_S):
            await rpc.call("initialize", dict(protocolVersion=1, clientCapabilities={},
                                              clientInfo=dict(name="xo_space", version="1")), timeout=None)
            opened = await rpc.call("session/new", dict(cwd=cwd, mcpServers=[]), timeout=None)
        found = models_from(opened)
        if not found:
            raise c.RuntimeFailure("protocol", "Grok offered no model")
        return found
    except (c.RuntimeFailure, OSError, TimeoutError) as error:
        raise c.RuntimeFailure("protocol", FAILED, retryable=True) from error
    finally:
        if rpc is not None:
            if opened:
                with contextlib.suppress(c.RuntimeFailure, TimeoutError):     # the list is already read
                    await rpc.call("session/delete", {"sessionId": opened.get("sessionId")},
                                   timeout=DELETE_TIMEOUT_S)
            await rpc.close()
