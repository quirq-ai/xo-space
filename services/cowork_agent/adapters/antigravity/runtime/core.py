"""The agy runtime: storm's contract (``adapters/contract.py``) on agy's
headless stream-json (storm ch 04), or on ``agy acp`` (the Agent Client
Protocol, agy 1.5.15+), chosen per session by ``transport_for``.

Loaded as capability ``runtime``: ``load_capability("runtime",
agent="antigravity").runtime()`` returns the one ``AgyRuntime``. Core opens
sessions with ``await runtime.open(spec, host, session_id=...)``; each runs
its own ``agy`` process (and another after an interrupt or an update, on the
same conversation). Everything agy-specific (the wire, the hook, the plugin,
agy's files) stays in this package, which imports no FastAPI, no storm and no
other agent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from services.cowork_agent.adapters.antigravity.runtime import install, support, transcript
from services.cowork_agent.adapters.antigravity.runtime.acp_session import AcpSession
from services.cowork_agent.adapters.antigravity.runtime import config
from services.cowork_agent.adapters.antigravity.runtime.account import (
    USAGE_ARGV,
    UsageGuard,
    command_data,
    parse_usage,
)
from services.cowork_agent.adapters.antigravity.lifecycle import VERSION_FLOOR, find_binary, update_note, version_tuple
from services.cowork_agent.adapters.antigravity.lifecycle.login import AUTH_VARS, account_fingerprint, logged_in
from services.cowork_agent.adapters.antigravity.runtime.env import probe_env
from services.cowork_agent.adapters.antigravity.runtime.hooks import socket_folder
from services.cowork_agent.adapters.antigravity.runtime.session import AgySession
from services.cowork_agent.adapters.kept_check import KeptProbe, saved_models
from services.cowork_agent.adapters.contract import (
    CONTRACT_VERSION,
    merged_efforts,
    EffortOption,
    FeatureList,
    Host,
    Launcher,
    ModelInfo,
    RunInfo,
    RuntimeFailure,
    RuntimeInfo,
    SessionInfo,
    SessionSpec,
    SupportReport,
    TranscriptPage,
    UsageSnapshot,
)
from services.storage.atomic_write import write_json_atomic
from services.storage.layout import cache_dir, run_dir
from utils.commands import spawn_stream

#: How sessions talk to agy: ``acp`` (``agy acp``) or ``print`` (headless
#: stream-json), as ``config.transport()`` says. ACP needs agy
#: ``ACP_MIN_VERSION``, the version XO is tested on (``VERSION_FLOOR``); an
#: older agy, or a spec only print mode serves (an output schema), runs on print.
ACP_MIN_VERSION = VERSION_FLOOR
PROBE_TIMEOUT_S = 60.0
KILL_GRACE_S = 2.0
#: How long a failed model or usage probe is answered from memory.
FAILURE_TTL_S = 30.0
#: How long agy's usage report is trusted before it is read again.
USAGE_TTL_S = 300.0
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_VERSION = re.compile(r"(\d+\.\d+\.\d+\S*)")
_MODEL_ROW = re.compile(r"^([A-Za-z0-9][\w.:-]*)\t(.+?)\s*$")
#: agy's thought levels as its ACP sessions listed them, kept across restarts (a cache: safe to delete).
ORDER_FILE = "agy-effort-order.json"
logger = logging.getLogger(__name__)


def transport_for(cli_version: str | None, spec: SessionSpec | None = None) -> str:
    """``acp`` when agy's settings choose it (the default), agy is new enough
    for it and the spec needs nothing only print mode has; else ``print``."""
    if config.transport() != "acp":
        return "print"
    found = version_tuple(cli_version)
    if found is None or found < ACP_MIN_VERSION:
        return "print"
    if spec is not None and spec.output_schema is not None:
        return "print"
    return "acp"


class _Executor:
    """``contract.Launcher`` for the runtime's own model-free probes
    (sessions start through the Host's launcher)."""

    async def spawn(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str], label: str):
        return await spawn_stream(argv, cwd=cwd, env=env, label=label)


#: ``agy --output-format json models``: the list as JSON (``command.data.models``), model-free.
MODELS_ARGV = ("--output-format", "json", "models")


_LEVEL_LABEL = re.compile(r"^(.*\S)\s*\(([^()]+)\)\s*$")   # agy's "<Name> (<Level>)"
_EFFORT_SCALE = re.compile(r"^\s*--effort\b.*\(([a-z0-9_|-]+)\)\s*$", re.M)   # ``agy --help``: "--effort … (low|…|max)"


def effort_scale(help_text: str) -> tuple[str, ...]:
    """agy's efforts, lowest first, as ``agy --help`` lists them for ``--effort``; () when it doesn't say."""
    found = _EFFORT_SCALE.search(help_text or "")
    return tuple(found.group(1).split("|")) if found else ()


def _level(model_id: str, name: str | None) -> tuple[str, str, str, str] | None:
    """``(base, level, label, name)`` when agy names the id as one level of a model: the label's
    ``(<Level>)`` is the id's ``-<level>`` suffix."""
    found = _LEVEL_LABEL.match(name or "")
    level = found.group(2).strip().lower().replace(" ", "") if found else ""
    if not level or not model_id.endswith(f"-{level}") or len(model_id) == len(level) + 1:
        return None
    return model_id[:-len(level) - 1], level, found.group(2).strip(), found.group(1)


def models_from(text: str, scale: tuple[str, ...] = ()) -> list[ModelInfo]:
    """agy's models (JSON ``{id, label}`` or ``id TAB name`` rows); ids labelled as levels of one model become its efforts, by ``scale``."""
    data = command_data(text)
    if data is not None and isinstance(data.get("models"), list):
        rows = [(m["id"], m.get("label") if isinstance(m.get("label"), str) else None) for m in data["models"]
                if isinstance(m, dict) and isinstance(m.get("id"), str) and _MODEL_ROW.match(f"{m['id']}\tx")]
    else:
        rows = [(m.group(1), m.group(2)) for line in text.splitlines() if (m := _MODEL_ROW.match(line.strip("\r")))]
    groups: dict[str, list[tuple[str, tuple[str, str, str, str] | None, str | None]]] = {}
    for model_id, name in rows:
        found = _level(model_id, name)
        groups.setdefault(found[0] if found else model_id, []).append((model_id, found, name))
    out = []
    for n, (base, members) in enumerate(groups.items()):
        levels = [(i, found) for i, found, _ in members if found]
        if len(levels) < 2 or len(members) != len(levels):         # levels of one model: two or more, nothing else
            out.extend(ModelInfo(id=i, name=name, is_default=n == 0 and k == 0, takes_effort=False)
                       for k, (i, _f, name) in enumerate(members))
            continue
        ranked = sorted(levels, key=lambda lv: scale.index(lv[1][1]) if lv[1][1] in scale else len(scale))
        options = tuple(EffortOption(id=f[1], label=f[2]) for _, f in ranked)
        out.append(ModelInfo(id=base, name=levels[0][1][3], effort_options=options, default_effort=levels[0][1][1],
                             is_default=n == 0, takes_effort=True, aliases={i: f[1] for i, f in levels}))
    return out


def _read_order() -> tuple[str, ...]:
    try:
        saved = json.loads((cache_dir() / ORDER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return tuple(e for e in saved if isinstance(e, str)) if isinstance(saved, list) else ()


def ranked(models: list[ModelInfo], order: tuple[str, ...]) -> list[ModelInfo]:
    """Each model's levels in ``order`` (agy's own, lowest first); levels it doesn't name keep their place after."""
    def rank(option: EffortOption) -> int:
        return order.index(option.id) if option.id in order else len(order)
    return [replace(m, effort_options=tuple(sorted(m.effort_options, key=rank))) if len(m.effort_options) > 1 else m
            for m in models]


class AgyRuntime:
    name = support.AGENT
    contract_version = CONTRACT_VERSION

    def __init__(self, *, launcher: Launcher | None = None) -> None:
        self._launcher = launcher or _Executor()
        self._guards: dict[str | None, UsageGuard] = {}
        # The version per (binary, its mtime) (a failure isn't kept); the model list per binary and account;
        # the usage windows of the current account, read again after USAGE_TTL_S. One probe of each at a
        # time, shared across event loops; a failure kept FAILURE_TTL_S.
        self._versions = KeptProbe[str]("agy's version", retry_after_s=0)
        self._models = KeptProbe[list[ModelInfo]]("agy's model list", retry_after_s=lambda: FAILURE_TTL_S,
                                                 persist="antigravity-models", restore=saved_models)
        self._usage = KeptProbe[None]("agy's usage", retry_after_s=lambda: FAILURE_TTL_S,
                                      answer_for_s=lambda: USAGE_TTL_S)
        self._plugin_ok: set[tuple] = set()
        self._cli_version: str | None = None
        self._order: tuple[str, ...] | None = None    # agy's thought levels, lowest first, as its ACP sessions list them

    def binary(self) -> str:
        return find_binary()

    # ── what it offers ───────────────────────────────────────────────────

    def check(self, spec: SessionSpec) -> SupportReport:
        return support.check(spec)

    def features(self) -> FeatureList:
        return support.features(self._cli_version, auth_env=AUTH_VARS, transport=transport_for(self._cli_version))

    async def describe(self) -> RuntimeInfo:
        binary = self.binary()
        self._cli_version = await self._version(binary)
        signed_in = await asyncio.to_thread(logged_in)
        account = await asyncio.to_thread(account_fingerprint) if signed_in else None
        place = await asyncio.to_thread(install.plugin_dir)
        probes = {"plugin": str(place), "transport": transport_for(self._cli_version), "auto": "agy's own Auto"}
        note = update_note(self._cli_version)
        if note is not None:
            probes["update"] = note
        return RuntimeInfo(cli_path=binary, cli_version=self._cli_version, logged_in=signed_in, account=account,
                           probes=probes)

    async def _run(self, argv: list[str], *, label: str, stdin: bytes | None = None,
                   timeout: float = PROBE_TIMEOUT_S, with_stderr: bool = False) -> tuple[int, str]:
        """One model-free agy call in an empty folder: its exit and stdout (then its stderr, when asked)."""
        env = await asyncio.to_thread(probe_env, label)
        with tempfile.TemporaryDirectory(prefix="xo-agy-probe-") as cwd:
            try:
                handle = await self._launcher.spawn(argv, cwd=cwd, env=env, label=label)
            except OSError as exc:
                raise RuntimeFailure("cli_missing", f"the agy CLI can't be started ({argv[0]}: "
                                                    f"{exc.strerror or exc}); install it, or point AGY_CLI_PATH "
                                                    "at an executable agy") from exc
            try:
                if stdin is not None:
                    await handle.write(stdin)
                await handle.close_stdin()

                async def read(stream) -> list[bytes]:
                    return [line async for line in stream]

                async def collect() -> tuple[int, str]:
                    lines, errors = await asyncio.gather(read(handle.lines()),
                                                         read(handle.stderr()) if with_stderr else asyncio.sleep(0, []))
                    return await handle.wait(), b"\n".join([*lines, *errors]).decode(errors="replace")
                return await asyncio.wait_for(collect(), timeout)
            except asyncio.TimeoutError as exc:
                raise RuntimeFailure("timeout", f"agy {' '.join(argv[1:3])} didn't finish", retryable=True) from exc
            finally:
                await handle.terminate(KILL_GRACE_S)

    async def _version(self, binary: str) -> str:
        key = (binary, await asyncio.to_thread(_mtime_ns, binary))

        async def read() -> str:
            code, out = await self._run([binary, "--version"], label="agy probe")
            found = _VERSION.search(out) if code == 0 else None
            if found is None:
                raise RuntimeFailure("cli_missing", f"{binary} --version failed (exit {code})")
            return found.group(1)
        return await self._versions.get(key, read)

    async def models(self) -> list[ModelInfo]:
        """agy's own model list (``agy --output-format json models``, model-free), kept per
        installed binary and account."""
        binary = self.binary()
        key = (binary, await asyncio.to_thread(_mtime_ns, binary), await asyncio.to_thread(account_fingerprint))

        async def probe() -> list[ModelInfo]:
            code, out = await self._run([binary, *MODELS_ARGV], label="agy models probe")
            if code != 0:
                raise RuntimeFailure("auth_required", f"agy models listed nothing (exit {code}); is agy signed in?")
            found = models_from(out, await self._known_order() or await self._help_order(binary))
            if not found:
                raise RuntimeFailure("protocol", "agy models listed nothing; is agy signed in?")
            return found
        found = await self._models.get(key, probe)
        order = await self._known_order()
        return ranked(found, order) if order else list(found)

    async def _known_order(self) -> tuple[str, ...]:
        if self._order is None:
            self._order = await asyncio.to_thread(_read_order)
        return self._order

    def _learn_order(self, levels: tuple[str, ...]) -> None:
        order = merged_efforts((self._order or (), levels))
        if order != self._order:
            self._order = order
            try:
                write_json_atomic(cache_dir() / ORDER_FILE, list(order))
            except OSError as exc:
                logger.info("agy's effort order wasn't saved: %s", exc)

    async def _help_order(self, binary: str) -> tuple[str, ...]:
        """The fallback before any ACP session listed agy's levels: ``--effort``'s order in ``agy --help``."""
        try:
            _code, help_text = await self._run([binary, "--help"], label="agy effort order probe",
                                               with_stderr=True)      # agy prints its help on stderr
        except RuntimeFailure:
            help_text = ""
        order = effort_scale(help_text)
        if not order:
            logger.warning("agy's effort order is unknown (no ACP session listed it, --help names none); "
                           "levels keep agy's listed order")
        return order

    async def refresh_usage(self, *, force: bool = False) -> UsageGuard:
        """agy's usage windows (``agy --output-format json -p /usage``, model-free), read again
        once ``USAGE_TTL_S`` has passed."""
        account = await asyncio.to_thread(account_fingerprint)
        guard = self._guards.setdefault(account, UsageGuard())
        binary = self.binary()

        async def probe() -> None:
            code, out = await self._run([binary, *USAGE_ARGV], label="agy usage probe")
            windows = parse_usage(out)
            if code != 0 or not windows:
                raise RuntimeFailure("protocol", f"agy's usage report was empty (exit {code})")
            guard.update(windows)
        await self._usage.get(account, probe, fresh=force)
        return guard

    async def usage(self) -> UsageSnapshot:
        account = await asyncio.to_thread(account_fingerprint)
        try:
            guard = await self.refresh_usage()
        except RuntimeFailure:
            guard = self._guards.setdefault(account, UsageGuard())
        return replace(guard.snapshot(), account=account)

    async def read_usage(self) -> UsageSnapshot:
        """agy's usage windows read now, model-free (``usage_read``)."""
        guard = await self.refresh_usage(force=True)
        return replace(guard.snapshot(), account=await asyncio.to_thread(account_fingerprint), source="measured")

    async def check_plugin(self, digest: str) -> None:
        """agy lists XO's plugin, enabled, with its hook (``agy plugin list
        --json``, once per binary and plugin version). A plugin the person
        turned off is theirs to turn on again: XO doesn't."""
        binary = self.binary()
        key = (binary, await asyncio.to_thread(_mtime_ns, binary), digest, await asyncio.to_thread(_plugin_state))
        if key in self._plugin_ok:
            return
        try:
            code, out = await self._run([binary, "plugin", "list", "--json"], label="agy plugin probe")
            listed = json.loads(out[out.find("["):]) if "[" in out else None
        except (RuntimeFailure, ValueError):
            return                              # can't tell: the hook fails closed if it isn't there
        if code != 0 or not isinstance(listed, list):
            return
        mine = next((p for p in listed if isinstance(p, dict) and p.get("name") == install.PLUGIN_NAME), None)
        if mine is None:
            raise RuntimeFailure("spec_refused", f"agy doesn't list XO's plugin at {install.plugin_dir()}, so XO "
                                                 "can't check its actions; check agy's plugin settings")
        if mine.get("enabled") is False:
            raise RuntimeFailure("spec_refused", "XO's agy plugin is turned off, so XO can't check agy's actions; "
                                                 f"turn it on with `agy plugin enable {install.PLUGIN_NAME}`")
        self._plugin_ok.add(key)

    # ── sessions ─────────────────────────────────────────────────────────

    async def open(self, spec: SessionSpec, host: Host, *, session_id: str) -> AgySession:
        if not _SESSION_ID.fullmatch(session_id):
            raise RuntimeFailure("spec_refused", f"not a session id: {session_id!r} (letters, digits, _ and -)")
        report = self.check(spec)
        names = [s.name for s in spec.mcp_servers]

        async def prepare() -> None:
            """Before each agy process of the session: XO's plugin as XO
            wrote it (a byte compare when nothing changed), and listed."""
            try:
                digest = await asyncio.to_thread(install.ensure, names)
            except install.InstallFailed as exc:
                raise RuntimeFailure("spec_refused", str(exc)) from exc
            await self.check_plugin(digest)
        account = await asyncio.to_thread(account_fingerprint)
        guard = self._guards.setdefault(account, UsageGuard())
        binary = self.binary()
        try:
            self._cli_version = await self._version(binary)
        except RuntimeFailure:
            pass                                # the session's own start says what's wrong
        kw: dict[str, Any] = dict(session_id=session_id, spec=spec, report=report, host=host, binary=binary,
                                  folder=socket_folder(run_dir(), session_id), guard=guard, prepare=prepare,
                                  usage_refresh=self.refresh_usage, models=self.models)
        if transport_for(self._cli_version, spec) == "acp":
            session: AgySession = AcpSession(**kw, on_levels=self._learn_order)
        else:
            session = AgySession(**kw)
        session.cli_version = self._cli_version
        await session.start()
        return session

    # ── agy's own files ──────────────────────────────────────────────────

    async def list_sessions(self, *, cwd: str | None = None, limit: int = 50) -> list[SessionInfo]:
        return await asyncio.to_thread(transcript.list_sessions, cwd=cwd, limit=limit)

    async def read_session(self, native_id: str, *, after: str | None = None, limit: int = 50) -> TranscriptPage:
        return await asyncio.to_thread(transcript.read, native_id, after=after, limit=limit)

    async def list_runs(self, native_id: str) -> list[RunInfo]:
        return await asyncio.to_thread(transcript.list_runs, native_id)

    async def read_run(self, native_id: str, run_id: str, *, after: str | None = None,
                       limit: int = 50) -> TranscriptPage:
        return await asyncio.to_thread(transcript.read_run, native_id, run_id, after=after, limit=limit)


def _plugin_state() -> tuple[int, ...]:
    """When agy's plugin settings or its plugin folders last changed: a
    plugin turned off, or another one added, is checked again."""
    from services.cowork_agent.adapters.antigravity.runtime.env import agy_home, config_root
    out = []
    for path in (config_root() / "config.json", agy_home() / "config.json", config_root() / "plugins",
                 agy_home() / "plugins"):
        try:
            out.append(path.stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


def _mtime_ns(binary: str) -> int:
    path = shutil.which(binary) or binary
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return 0


_RUNTIME: AgyRuntime | None = None


def runtime() -> AgyRuntime:
    """The agy runtime: one per server, so its usage guards (one per
    account), model list and plugin check are shared by every session."""
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = AgyRuntime()
    return _RUNTIME
