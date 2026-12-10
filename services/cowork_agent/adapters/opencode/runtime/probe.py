"""OpenCode's model list: a short-lived ACP session with no plugin and no prompt, deleted again."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from services.cowork_agent.acp.transport import AcpConnection
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.opencode import local_models, model_servers
from services.cowork_agent.adapters.opencode.runtime.config import session_config, write_config
from services.cowork_agent.adapters.opencode.runtime.env import FLAGS, config_location
from services.cowork_agent.adapters.opencode.runtime.support import AUTH_ENV
from utils.commands import spawn_stream

TIMEOUT_S = 30
DELETE_TIMEOUT_S = 5
FAILED = "Couldn't list OpenCode's models"


async def _refuse(method, params):
    raise NotImplementedError(method)


def _models(options) -> list[c.ModelInfo]:
    chosen = next((o for o in options or () if isinstance(o, dict) and o.get("id") == "model"), None)
    offered = [o for o in (chosen or {}).get("options") or () if isinstance(o, dict) and isinstance(o.get("value"), str)]
    if not offered:
        raise c.RuntimeFailure("protocol", "OpenCode offered no model")
    return [c.ModelInfo(id=o["value"], name=o.get("name"), is_default=o["value"] == chosen.get("currentValue"))
            for o in offered]


async def _list(binary: str, cwd: str, env: dict[str, str]) -> list[c.ModelInfo]:
    process = await spawn_stream([binary, "acp"], cwd=cwd, env=env, label="opencode models probe")
    rpc = AcpConnection(process, on_update=lambda method, params: None, on_request=_refuse)
    opened: dict = {}
    try:
        async with asyncio.timeout(TIMEOUT_S):
            await rpc.call("initialize", dict(protocolVersion=1, clientCapabilities={},
                                              clientInfo=dict(name="xo_space", version="1")), timeout=None)
            opened = await rpc.call("session/new", dict(cwd=cwd, mcpServers=[]), timeout=None)
        return _models(opened.get("configOptions"))
    finally:
        if opened:
            with contextlib.suppress(c.RuntimeFailure, TimeoutError):     # the list is already read
                await rpc.call("session/delete", {"sessionId": opened.get("sessionId")}, timeout=DELETE_TIMEOUT_S)
        await rpc.close()


async def models(binary: str, *, cwd: str) -> list[c.ModelInfo]:
    servers = await asyncio.to_thread(model_servers.saved)
    config = session_config(c.SessionSpec(cwd=cwd), plugin=None, prompt_file=None, servers=servers)
    path = write_config(Path(cwd), config, isolated=False)
    env = {**await asyncio.to_thread(base_env, names=AUTH_ENV), **await asyncio.to_thread(model_servers.keys),
           **config_location(path, False), **FLAGS}
    try:
        found = await _list(binary, cwd, env)
        return [m for m in found if not local_models.discovered_twin(m.id, servers)]
    except (c.RuntimeFailure, OSError, TimeoutError) as error:
        raise c.RuntimeFailure("protocol", FAILED, retryable=True) from error
