"""OpenCode over ACP (`opencode acp`), with XO's plugin and gate in front of its tool calls."""

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from services.cowork_agent.acp.runtime import AcpRuntime
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.kept_check import KeptProbe, saved_models, stamp
from services.cowork_agent.registry.agent_registry import get_agent
from services.cowork_agent.adapters.opencode import history, lifecycle, local_models, model_servers
from services.cowork_agent.adapters.opencode.lifecycle import BINARIES, PATH_ENV
from services.cowork_agent.adapters.opencode.lifecycle.logins import active_logins
from services.cowork_agent.adapters.opencode.runtime import limits, probe, support, tools
from services.cowork_agent.adapters.opencode.runtime.config import global_files, role_text, session_config, write_config
from services.cowork_agent.adapters.opencode.runtime.env import known_env, session_env
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from services.cowork_agent.adapters.opencode.runtime.session import UNLOADED, OpencodeSession, elicit, steer

PLUGIN = Path(__file__).with_name("plugin")
MODELS_FAILURE_TTL_S = 30
KEEP_WAITING_S = 5
MODEL_STATE = Path("opencode") / "model.json"
COMMS_WAIT_S = 10


class OpencodeRuntime(AcpRuntime):
    name = "opencode"
    identity = "opencode-login"
    lifecycle = lifecycle
    login_command = "opencode auth login"
    path_env = PATH_ENV
    binaries = BINARIES
    takes_effort = True
    tool_kinds = tools.TOOL_KINDS
    modes = support.MODES
    steer = staticmethod(steer)

    def __init__(self):
        super().__init__()
        self._models = KeptProbe[list[c.ModelInfo]]("OpenCode's model list", retry_after_s=MODELS_FAILURE_TTL_S,
                                                       wait_s=probe.MAX_PROBE_S + probe.DELETE_TIMEOUT_S + KEEP_WAITING_S,
                                                       persist="opencode-models", restore=saved_models)

    @property
    def auth_env(self):
        return known_env()

    @property
    def config_globs(self):
        return get_agent(self.name).project_config_paths

    def requests(self):
        return {"elicitation/create": elicit}

    def features(self):
        return support.features(super().features())

    def check(self, spec):
        return support.check(super().check, spec)

    async def _current(self):
        await self.describe()
        support.require_version(self.version)

    async def describe(self):
        info = await super().describe()
        return replace(info, account=await asyncio.to_thread(lifecycle.account)) if info.logged_in else info

    async def read_usage(self):
        return await limits.read(self.binary())

    async def models(self):
        binary = self.binary()
        await self._current()
        names = await asyncio.to_thread(known_env)
        keys = {name: value for name, value in (await asyncio.to_thread(base_env, names=names)).items()
                if name in names}
        servers, server_keys = await asyncio.to_thread(model_servers.snapshot)
        read_files = [binary, *global_files()]
        key = (await asyncio.to_thread(stamp, read_files, keys | server_keys),
               tuple(await asyncio.to_thread(active_logins)), json.dumps(servers, sort_keys=True))

        async def read():
            with tempfile.TemporaryDirectory(prefix="xo-opencode-probe-") as folder:
                return await probe.models(binary, folder, servers, server_keys)
        listed = [replace(m, source=server["title"]) if (server := local_models.owner(m.id, servers)) else m
                  for m in await self._models.get(key, read)]          # a local model says who serves it
        last = await asyncio.to_thread(self.last_used)
        if not last or not any(m.id == last for m in listed):     # unlisted (a provider gone): the probe's default
            return listed
        return [replace(m, is_default=m.id == last) for m in listed]

    @staticmethod
    def last_used():
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / MODEL_STATE
        try:
            recent = json.loads(state.read_text(encoding="utf-8"))["recent"][0]
            return f"{recent['providerID']}/{recent['modelID']}"
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None

    def _write_session_files(self, spec, gate, servers):
        plugin = Path(shutil.copytree(PLUGIN, gate.folder / "plugin"))     # OpenCode loads a plugin directory, not a file
        role = role_text(spec)
        prompt = gate.folder / "role.md" if role else None
        if prompt:
            prompt.write_text(role, encoding="utf-8")
        isolated = spec.isolation != "user"
        config = write_config(gate.folder, session_config(spec, plugin=plugin, prompt_file=prompt, role=role,
                                                          servers=servers), isolated=isolated)
        return session_env(spec, config_path=config, isolated=isolated, socket=gate.socket)

    async def open(self, spec, host, *, session_id):
        report = self.check(spec)
        binary = self.binary()
        await self._current()
        servers, keys = await asyncio.to_thread(model_servers.snapshot)
        if fix := await local_models.fix_for(spec.model, (servers, keys)):
            raise c.RuntimeFailure("protocol", fix, retryable=True)
        names = await asyncio.to_thread(known_env)
        env = await asyncio.to_thread(base_env, names=self.extra_env + names)
        env.update(spec.env)
        gate = OpencodeGate()
        session = None

        async def review(message):
            return await session.tool_hook(message)     # a plugin connects only once OpenCode runs, after `session` is set
        try:
            await gate.listen(review)
            gate.resources.enter_context(model_servers.protected(keys))
            env.update(keys)
            env.update(await asyncio.to_thread(self._write_session_files, spec, gate, servers))
            process = await host.launcher.spawn([binary, "acp"], cwd=spec.cwd, env=env, label=self.name)
        except BaseException:
            await gate.close()
            raise
        session = OpencodeSession(session_id, spec, host, report, process, guard=gate, dialect=self)
        try:
            await session.start(self.version, {}, identity=self.identity)
            if not await gate.activated():
                raise c.RuntimeFailure("spec_refused", f"{self.version} didn't load XO's plugin, so its tool "
                                       "calls can't be checked; the session was not opened")
            if not gate.alive:
                raise c.RuntimeFailure("spec_refused", UNLOADED)
            await self._require_comms(spec, gate)
            if spec.model or spec.effort:
                report = await session.update(model=spec.model, effort=spec.effort)
                refused = next((i for i in report.items if i.feature == "update.effort" and i.support == "refused"), None)
                if refused and spec.model:
                    raise c.RuntimeFailure("spec_refused", refused.note)
                if refused:     # OpenCode's last used model may have moved since the catalog was read
                    session.spec = replace(session.spec, effort=None)
                    session.notify("effort_unsupported", f"{refused.note}; started without an effort")
            if spec.model:
                self._require_model(spec.model, session)
        except c.RuntimeFailure as error:
            await session.abandon()
            if getattr(error, "rpc_code", None) == -32000 and "auth" in error.message.lower():
                raise c.RuntimeFailure("auth_required", f"Sign in using {self.login_command}") from error
            raise
        except BaseException:
            await session.abandon()
            raise
        return session

    @staticmethod
    async def _require_comms(spec, gate):
        names = [server.name for server in spec.mcp_servers if server.terminal_tools]

        def status(listed, name):
            return listed.get(name, {}).get("status", "pending")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(gate.mcp_until(lambda listed: all(status(listed, n) != "pending" for n in names)),
                                   COMMS_WAIT_S)
        for name in names:
            if (found := status(gate.mcp, name)) != "connected":
                raise c.RuntimeFailure("protocol", f"OpenCode can't use the conversation tools on {name} "
                                       f"({found}); XO will retry with backoff", retryable=True)

    @staticmethod
    def _require_model(asked, session):
        got = session.running()[0]
        if got != asked:
            raise c.RuntimeFailure("spec_refused", f"Your OpenCode workspace replaced the model {asked} with {got}")

    async def list_sessions(self, *, cwd=None, limit=50):
        return await asyncio.to_thread(history.sessions, cwd=cwd, limit=limit)

    async def read_session(self, native_id, *, after=None, limit=50):
        return await asyncio.to_thread(history.page, native_id, after=after, limit=limit)

    async def list_runs(self, native_id):
        return await asyncio.to_thread(history.runs, native_id)

    async def read_run(self, native_id, run_id, *, after=None, limit=50):
        if run_id not in {run.run_id for run in await self.list_runs(native_id)}:
            raise c.RuntimeFailure("session_not_found", "Run transcript unavailable")
        return await self.read_session(run_id, after=after, limit=limit)


_runtime = OpencodeRuntime()


def runtime():
    return _runtime
