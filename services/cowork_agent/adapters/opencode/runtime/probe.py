"""OpenCode's model list: a short-lived ACP session with no plugin and no prompt, deleted again."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from services.cowork_agent.acp.transport import AcpConnection, AcpResponseError
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import local_models
from services.cowork_agent.adapters.opencode.runtime.config import session_config, write_config
from services.cowork_agent.adapters.opencode.runtime.env import FLAGS, config_location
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


def option(options, option_id):
    return next((o for o in options or () if isinstance(o, dict) and o.get("id") == option_id), None)


def choices(options, option_id) -> list[str]:
    listed = (option(options, option_id) or {}).get("options") or ()
    return [o["value"] for o in listed if isinstance(o, dict) and isinstance(o.get("value"), str)]


def effort_options(options) -> tuple[c.EffortOption, ...] | None:
    chosen = option(options, EFFORT_OPTION)
    listed = [o for o in (chosen or {}).get("options") or () if isinstance(o, dict) and isinstance(o.get("value"), str)
              and o["value"] != "default"]
    return tuple(c.EffortOption(id=o["value"], label=o.get("name") or o["value"]) for o in listed) or None


def _models(options, per_model: dict[str, tuple[c.EffortOption, ...] | None]) -> list[c.ModelInfo]:
    chosen = option(options, "model")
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


async def _list(binary: str, cwd: str, env: dict[str, str]) -> list[c.ModelInfo]:
    process = await spawn_stream([binary, "acp"], cwd=cwd, env=env, label="opencode models probe")
    rpc = AcpConnection(process, on_update=lambda method, params: None, on_request=_refuse)
    opened: dict = {}
    per_model: dict[str, tuple[c.EffortOption, ...] | None] = {}
    refused: set[str] = set()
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
                    try:
                        reply = await rpc.call("session/set_config_option", dict(sessionId=opened.get("sessionId"),
                                                                                  configId="model", value=model.id),
                                               timeout=None)
                    except AcpResponseError as error:
                        # listed but not selectable (a free model withdrawn upstream): no session could run it,
                        # so it is left out instead of failing the whole list
                        logger.warning("opencode models probe: %s was refused (%s), left out", model.id, error.message)
                        refused.add(model.id)
                        continue
                    selected = reply.get("configOptions") if isinstance(reply, dict) else None
                    if (option(selected, "model") or {}).get("currentValue") == model.id:
                        per_model[model.id] = effort_options(selected)
        except TimeoutError:
            logger.warning("opencode models probe hit its %ss cap: %d of %d models' efforts not read (kept as "
                           "unknown)", MAX_PROBE_S, len(found) - len(per_model), len(found))
        return [m for m in _models(options, per_model) if m.id not in refused]
    finally:
        if opened:
            with contextlib.suppress(c.RuntimeFailure, TimeoutError):     # the list is already read
                await rpc.call("session/delete", {"sessionId": opened.get("sessionId")}, timeout=DELETE_TIMEOUT_S)
        await rpc.close()


async def models(binary: str, cwd: str, servers: list[dict], env: dict[str, str]) -> list[c.ModelInfo]:
    config = session_config(c.SessionSpec(cwd=cwd), plugin=None, prompt_file=None, role="", servers=servers)
    path = await asyncio.to_thread(write_config, Path(cwd), config, isolated=False)
    try:
        found = await _list(binary, cwd, {**env, **config_location(path, False), **FLAGS})
        return [m for m in found if not local_models.discovered_twin(m.id, servers)]
    except (c.RuntimeFailure, OSError, TimeoutError) as error:
        raise c.RuntimeFailure("protocol", FAILED, retryable=True) from error
