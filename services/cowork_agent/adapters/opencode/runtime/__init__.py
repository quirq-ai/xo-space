"""OpenCode over ACP (`opencode acp`), with XO's plugin and gate in front of its tool calls."""

import asyncio
import contextlib
import hashlib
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
from services.cowork_agent.adapters.opencode.lifecycle import logins
from services.cowork_agent.adapters.opencode.lifecycle.logins import active_logins
from services.cowork_agent.adapters.opencode.runtime import limits, probe, support, tools
from services.cowork_agent.adapters.opencode.runtime.config import global_files, role_text, session_config, write_config
from services.cowork_agent.adapters.opencode.runtime.env import known_env, session_env
from services.cowork_agent.adapters.opencode.runtime.gate import LOAD_WAIT_S, OpencodeGate
from services.cowork_agent.adapters.opencode.runtime.session import UNLOADED, OpencodeSession, elicit, steer
from services.storage.atomic_write import write_text_durable
from services.storage.layout import run_dir

PLUGIN = Path(__file__).with_name("plugin")
MODELS_FAILURE_TTL_S = 30
KEEP_WAITING_S = 5
MODEL_STATE = Path("opencode") / "model.json"
COMMS_WAIT_S = 10


def config_fingerprint(servers, keys) -> str:
    """A digest of what an OpenCode process signs in with: the model servers
    and their keys it was given, its provider variables and its active logins
    (their ids, never a credential). A token refresh moves none of them.
    Raises ``OSError`` while its login database can't be read. Blocking."""
    found = logins.read_active()
    if found is None:
        raise OSError("OpenCode's login database can't be read now")
    env = base_env(names=known_env())
    digest = hashlib.sha256(json.dumps(servers, sort_keys=True).encode() + b"\0")
    for name, value in sorted({**keys, **{n: env.get(n, "") for n in known_env()}}.items()):
        digest.update(name.encode() + b"=" + value.encode() + b"\0")
    for login in sorted(found, key=lambda login: login.id):
        digest.update(f"{login.id}\0{login.integration}\0{login.method}\0".encode())
    return digest.hexdigest()


# One role file per session, in its run folder: OpenCode reads a new path as new instructions, so restarts reuse it.
def role_file(session_id: str) -> Path:
    return run_dir() / session_id / "opencode-role.md"


class OpencodeRuntime(AcpRuntime):
    name = "opencode"
    identity = "opencode-login"
    lifecycle = lifecycle
    login_command = "opencode auth login"
    path_env = PATH_ENV
    binaries = BINARIES
    takes_effort = True
    tool_kinds = tools.TOOL_KINDS

    def outcome(self, raw):
        return (raw.get("metadata") or {}).get("exit"), None

    steer = staticmethod(steer)
    #: OpenCode compacts once a prompt reaches its window less max(15%, 16k): 170k of 200k, the window it
    #: assumes for a model that names none (OpenCode 2.6, packages/core/src/session/compaction.ts). A
    #: coordinator is replaced at 40% of the window its turns report (codex's rule), inferred for any window:
    #: OpenCode runs any model, so no list of windows fits.
    replace_at = ("*:40%:inferred",)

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

    def login_fingerprint(self):
        return config_fingerprint(*model_servers.snapshot())

    def features(self):
        return support.features(super().features())

    def check(self, spec):
        return support.check(super().check, spec)

    async def _current(self):
        await super().describe()
        support.require_version(self.version)

    async def describe(self):
        info = await super().describe()
        return replace(info, account=await asyncio.to_thread(lifecycle.account)) if info.logged_in else info

    async def read_usage(self):
        return await limits.read(self.binary())

    async def models(self):
        binary = self.binary()
        await self._current()

        def inputs():
            names = known_env()
            env = base_env(names=names)
            servers, keys = model_servers.snapshot()
            auth = {name: env[name] for name in names if name in env}
            key = stamp([binary, *global_files()], auth | keys), tuple(active_logins()), json.dumps(servers, sort_keys=True)
            return key, servers, keys, env

        key, servers, keys, env = await asyncio.to_thread(inputs)

        async def read():
            with tempfile.TemporaryDirectory(prefix="xo-opencode-probe-") as folder, model_servers.protected(keys):
                return await probe.models(binary, folder, servers, env | keys)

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

    def _write_session_files(self, spec, gate, servers, session_id):
        plugin = Path(shutil.copytree(PLUGIN, gate.folder / "plugin"))     # OpenCode loads a plugin directory, not a file
        role = role_text(spec)
        prompt = role_file(session_id) if role and not (spec.system_prompt and spec.system_prompt.mode == "replace") else None
        if prompt:
            prompt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_text_durable(prompt, role)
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
        env = await asyncio.to_thread(lambda: base_env(names=self.extra_env + known_env()))
        env.update(spec.env)
        fingerprint = await self.spawn_fingerprint(lambda: config_fingerprint(servers, keys))
        gate = OpencodeGate(tuple(s.name for s in spec.mcp_servers if s.terminal_tools))
        session = None

        async def review(message):
            return await session.tool_hook(message)     # a plugin connects only once OpenCode runs, after `session` is set
        try:
            await gate.listen(review)
            gate.resources.enter_context(model_servers.protected(keys))
            env.update(keys)
            env.update(await asyncio.to_thread(self._write_session_files, spec, gate, servers, session_id))
            process = await host.launcher.spawn([binary, "acp"], cwd=spec.cwd, env=env, label=self.name)
        except BaseException:
            await gate.close()
            raise
        session = OpencodeSession(session_id, spec, host, report, process, guard=gate, dialect=self,
                                  fingerprint=fingerprint)
        try:
            await session.start(self.version, {}, identity=self.identity)
            if not await gate.activated():
                raise c.RuntimeFailure("spec_refused", f"{self.version} didn't load XO's plugin, so its tool "
                                       "calls can't be checked; the session was not opened")
            if not gate.alive:
                raise c.RuntimeFailure("spec_refused", UNLOADED)
            await self._require_comms(gate)
            if spec.model or spec.effort:
                await self._until_loaded(session, spec)
                report = await session.update(model=spec.model, effort=spec.effort)
                refused = next((i for i in report.items if i.support == "refused"), None)
                if refused:
                    raise c.RuntimeFailure("spec_refused", refused.note)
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
    async def _require_comms(gate):
        names = gate.required
        if not names:
            return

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
    async def _until_loaded(session, spec):
        """OpenCode opens a session before every provider has loaded: the chosen model isn't listed yet, and its
        stand-in for the person's default model has no efforts (XO asks none of a default that takes none)."""
        def loaded(options):
            return spec.model in probe.choices(options, "model") if spec.model else probe.effort_options(options)
        try:
            async with asyncio.timeout(LOAD_WAIT_S):
                await session.options_until(loaded)
        except TimeoutError:
            raise c.RuntimeFailure("protocol", f"OpenCode still doesn't offer {spec.model or f'{spec.effort} effort'} "
                                   f"after {LOAD_WAIT_S} s", retryable=True) from None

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
