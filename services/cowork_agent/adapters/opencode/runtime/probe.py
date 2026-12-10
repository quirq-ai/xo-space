"""OpenCode's model list: a short-lived ACP session with no plugin and no prompt, deleted again."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path

from services.cowork_agent.acp.transport import AcpConnection
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.opencode.runtime.config import session_config, write_config
from services.cowork_agent.adapters.opencode.runtime.env import FLAGS
from services.cowork_agent.adapters.opencode.runtime.support import AUTH_ENV
from utils.commands import spawn_stream

TIMEOUT_S = 30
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
    try:
        await rpc.call("initialize", dict(protocolVersion=1, clientCapabilities={},
                                          clientInfo=dict(name="xo_space", version="1")), timeout=None)
        opened = await rpc.call("session/new", dict(cwd=cwd, mcpServers=[]), timeout=None)
        try:
            return _models(opened.get("configOptions"))
        finally:
            with contextlib.suppress(c.RuntimeFailure, TimeoutError):     # the list is already read
                await rpc.call("session/delete", {"sessionId": opened.get("sessionId")}, timeout=5)
    finally:
        await rpc.close()


async def models(binary: str, *, cwd: str) -> list[c.ModelInfo]:
    with tempfile.TemporaryDirectory(prefix="xo-opencode-probe-") as folder:
        config = session_config(c.SessionSpec(cwd=cwd), plugin=Path(folder), prompt_file=None)
        config.pop("plugins")       # the probe is a model-free session: XO's gate has nothing to review
        path = write_config(Path(folder), config, isolated=False)
        env = {**await asyncio.to_thread(base_env, names=AUTH_ENV), "OPENCODE_CONFIG": str(path), **FLAGS}
        try:
            async with asyncio.timeout(TIMEOUT_S):
                return await _list(binary, cwd, env)
        except (c.RuntimeFailure, OSError, TimeoutError) as error:
            raise c.RuntimeFailure("protocol", FAILED, retryable=True) from error
