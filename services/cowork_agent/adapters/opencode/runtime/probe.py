"""OpenCode's model list: a short-lived ACP session with no plugin and no prompt, deleted again."""

from __future__ import annotations

import asyncio
import contextlib
import logging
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
PER_MODEL_S = 2
MAX_PROBE_S = 60
EFFORT_OPTION = "effort"
DELETE_TIMEOUT_S = 5
logger = logging.getLogger(__name__)
FAILED = "Couldn't list OpenCode's models"


async def _refuse(method, params):
    raise NotImplementedError(method)


def _option(options, option_id):
    return next((o for o in options or () if isinstance(o, dict) and o.get("id") == option_id), None)


def _efforts(options) -> tuple[c.EffortOption, ...] | None:
    chosen = _option(options, EFFORT_OPTION)
    listed = [o for o in (chosen or {}).get("options") or () if isinstance(o, dict) and isinstance(o.get("value"), str)
              and o["value"] != "default"]
    return tuple(c.EffortOption(id=o["value"], label=o.get("name") or o["value"]) for o in listed) or None


def _models(options, per_model: dict[str, tuple[c.EffortOption, ...] | None]) -> list[c.ModelInfo]:
    chosen = _option(options, "model")
    offered = [o for o in (chosen or {}).get("options") or () if isinstance(o, dict) and isinstance(o.get("value"), str)]
    if not offered:
        raise c.RuntimeFailure("protocol", "OpenCode offered no model")
    found = []
    for o in offered:
        efforts = per_model.get(o["value"])
        read = o["value"] in per_model                      # unread: effort unknown, so takes_effort with none listed
        found.append(c.ModelInfo(id=o["value"], name=o.get("name"), effort_options=efforts or (),
                                 takes_effort=bool(efforts) or not read, is_default=o["value"] == chosen.get("currentValue")))
    return found


async def _list(binary: str, cwd: str, env: dict[str, str]) -> tuple[list[c.ModelInfo], int]:
    process = await spawn_stream([binary, "acp"], cwd=cwd, env=env, label="opencode models probe")
    rpc = AcpConnection(process, on_update=lambda method, params: None, on_request=_refuse)
    opened: dict = {}
    per_model: dict[str, tuple[c.EffortOption, ...] | None] = {}
    try:
        started = asyncio.get_running_loop().time()
        async with asyncio.timeout(TIMEOUT_S):
            await rpc.call("initialize", dict(protocolVersion=1, clientCapabilities={},
                                              clientInfo=dict(name="xo_space", version="1")), timeout=None)
            opened = await rpc.call("session/new", dict(cwd=cwd, mcpServers=[]), timeout=None)
        options = opened.get("configOptions")
        found = _models(options, {})
        deadline = started + min(TIMEOUT_S + PER_MODEL_S * len(found), MAX_PROBE_S)
        try:
            async with asyncio.timeout_at(deadline):
                for model in found:
                    reply = await rpc.call("session/set_config_option", dict(sessionId=opened.get("sessionId"),
                                                                              configId="model", value=model.id), timeout=None)
                    per_model[model.id] = _efforts(reply.get("configOptions") if isinstance(reply, dict) else None)
        except TimeoutError:
            logger.warning("opencode models probe hit its %ss cap: %d of %d models' efforts not read (kept as "
                           "unknown)", MAX_PROBE_S, len(found) - len(per_model), len(found))
        return _models(options, per_model), len(found) - len(per_model)
    finally:
        if opened:
            with contextlib.suppress(c.RuntimeFailure, TimeoutError):     # the list is already read
                await rpc.call("session/delete", {"sessionId": opened.get("sessionId")}, timeout=DELETE_TIMEOUT_S)
        await rpc.close()


async def models(binary: str, *, cwd: str) -> tuple[list[c.ModelInfo], int]:
    servers = await asyncio.to_thread(model_servers.saved)
    config = session_config(c.SessionSpec(cwd=cwd), plugin=None, prompt_file=None, servers=servers)
    path = write_config(Path(cwd), config, isolated=False)
    env = {**await asyncio.to_thread(base_env, names=AUTH_ENV), **await asyncio.to_thread(model_servers.keys),
           **config_location(path, False), **FLAGS}
    try:
        found, unread = await _list(binary, cwd, env)
        return [m for m in found if not local_models.discovered_twin(m.id, servers)], unread
    except (c.RuntimeFailure, OSError, TimeoutError) as error:
        raise c.RuntimeFailure("protocol", FAILED, retryable=True) from error
