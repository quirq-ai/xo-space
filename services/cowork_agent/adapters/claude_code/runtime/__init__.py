"""The claude_code runtime: storm's contract (``adapters/contract.py``) on
Claude Code's stream-json control protocol (storm ch 02).

Loaded as capability ``runtime``: ``load_capability("runtime",
agent="claude_code").runtime()`` returns the one ``ClaudeRuntime``. Core opens
sessions with ``await runtime.open(spec, host, session_id=...)``; everything
CLI-specific (flags, wire format, tool names, env, files) stays in this
package, which imports no FastAPI, no storm and no other agent.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Sequence

from services.cowork_agent.adapters.claude_code.runtime import probe, support, transcript, usage_read
from services.cowork_agent.adapters.claude_code.runtime.account import (
    UsageGuard,
    account_fingerprint,
    api_key_login,
    login_fingerprint,
)
from services.cowork_agent.adapters.claude_code.runtime.command import credential_ask_rules
from services.cowork_agent.adapters.claude_code.runtime.env import session_env
from services.cowork_agent.adapters.claude_code.runtime.session import ClaudeSession
from services.cowork_agent.adapters.kept_check import KeptProbe, saved_models
from services.cowork_agent.adapters.claude_code.lifecycle import CLI_PATH_ENV, DEFAULT_BINARY, find_binary  # noqa: F401 - re-exported
from services.cowork_agent.adapters.contract import (
    CONTRACT_VERSION,
    REVIEWED_BY_HOST,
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
from services.storage.layout import run_dir
from services.storage.paths import quirq_state_dir
from utils.commands import spawn_stream

#: How long a failed model probe is answered from memory instead of starting
#: claude again (a missing or hung CLI would otherwise cost a process, and up to
#: the probe's timeout, on every /api/models call).
MODELS_FAILURE_TTL_S = 30.0
#: Claude Code's own built-in limits on sub-agents (ch 01 §3.6).
BUILT_IN_LIMITS = {"max_subagents": 20, "max_depth": 3}
#: Where agy keeps its login (``antigravity-oauth-token`` and, from agy 1.6,
#: ``-unified``); a credential path every claude session asks about (ch 16
#: §11.5). Named here, not imported: an adapter never imports another agent's.
AGY_TOKEN_FILE = Path("~/.gemini/antigravity-cli/antigravity-oauth-token*")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class _Executor:
    """``contract.Launcher`` on the one executor, for the runtime's own
    model-free probes (sessions start through the Host's launcher)."""

    async def spawn(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str], label: str):
        return await spawn_stream(argv, cwd=cwd, env=env, label=label)


class ClaudeRuntime:
    name = support.AGENT
    contract_version = CONTRACT_VERSION

    def __init__(self, *, launcher: Launcher | None = None, claude_home: Path | None = None) -> None:
        self._launcher = launcher or _Executor()
        self._claude_home = claude_home
        self._guards: dict[str | None, UsageGuard] = {}     # one per account
        # Both kept per (binary, its mtime, login): the version and auth status (a failure isn't kept), and
        # the model list (a failure kept MODELS_FAILURE_TTL_S; a waiter gives up after the probe's own time).
        self._probed = KeptProbe[tuple[str, dict]]("claude's version and login", retry_after_s=0)
        self._models = KeptProbe[list[ModelInfo]](
            "claude's model list", retry_after_s=lambda: MODELS_FAILURE_TTL_S,
            wait_s=lambda: probe.INITIALIZE_PROBE_TIMEOUT_S + probe.KILL_GRACE_S, persist="claude_code-models",
            restore=saved_models)
        self._cli_version: str | None = None

    @property
    def claude_home(self) -> Path:
        return self._claude_home or Path.home() / ".claude"

    def binary(self) -> str:
        return find_binary()

    async def _probe_env(self) -> dict[str, str]:
        return await asyncio.to_thread(session_env, switches={}, spec_env={}, label="claude probe")

    # ── what it offers ───────────────────────────────────────────────────

    def check(self, spec: SessionSpec) -> SupportReport:
        return support.check(spec)

    def features(self) -> FeatureList:
        return support.features(self._cli_version)

    async def describe(self) -> RuntimeInfo:
        """The CLI, its login and the account it runs on. The two model-free
        probes are kept per installed binary and login, so asking again (the
        engine does at every cold start) is cheap; the account is read each
        time."""
        binary = self.binary()
        key = (binary, await asyncio.to_thread(_mtime_ns, binary),
               await asyncio.to_thread(login_fingerprint, self.claude_home))
        version, status = await self._probed.get(key, lambda: self._probe_login(binary))
        self._cli_version = version
        logged_in = bool(status.get("loggedIn"))
        account = await self._account() if logged_in else None
        return RuntimeInfo(cli_path=binary, cli_version=version, logged_in=logged_in, account=account,
                           via_api_key=status.get("apiKeySource") == "ANTHROPIC_API_KEY",
                           limits=dict(BUILT_IN_LIMITS),
                           probes={"sandbox": "not run by this runtime", "plan": status.get("subscriptionType"),
                                   "auth": status.get("authMethod")})

    async def _probe_login(self, binary: str) -> tuple[str, dict]:
        env, home = await self._probe_env(), str(Path.home())
        code, out = await probe.run(self._launcher, [binary, "--version"], env=env, cwd=home)
        version = out[0].decode(errors="replace").split()[0] if code == 0 and out and out[0].strip() else None
        if version is None:
            raise RuntimeFailure("cli_missing", f"{binary} --version failed (exit {code})")
        code, out = await probe.run(self._launcher, [binary, "auth", "status", "--json"], env=env, cwd=home)
        try:
            status = json.loads(b"\n".join(out)) if out else {}
        except ValueError:
            status = {}
        return version, status if isinstance(status, dict) else {}

    async def models(self) -> list[ModelInfo]:
        """claude's own model list, from a model-free ``initialize``; kept per
        installed binary and login. One probe at a time: callers that arrive
        while it runs wait for it (at most the probe's own timeout) and share
        its answer, success or failure. A failed probe is kept for
        ``MODELS_FAILURE_TTL_S``, so ``/api/models`` never starts a CLI per
        call; a changed binary or login asks again at once.

        ``/api/models`` calls this on several worker threads, each with its
        own event loop: ``KeptProbe`` shares one probe across them."""
        binary = self.binary()
        key = (binary, await asyncio.to_thread(_mtime_ns, binary),
               await asyncio.to_thread(login_fingerprint, self.claude_home))

        async def read() -> list[ModelInfo]:
            reply = await probe.initialize(self._launcher, binary, env=await self._probe_env())
            if isinstance(reply.get("claude_code_version"), str):
                self._cli_version = reply["claude_code_version"]
            return _models(reply.get("models"))
        return list(await self._models.get(key, read))

    async def usage(self) -> UsageSnapshot:
        """The current account's last rate-limit state."""
        account = await self._account()
        return replace(self._guard_for(account).snapshot(), account=account)

    async def read_usage(self) -> UsageSnapshot:
        """The current account's usage, read now with no model call
        (``usage_read``): claude's own ``get_usage`` answer, which claude
        fetches with its own login; XO never reads the token. A login by API
        key has nothing to read: it is paid usage, all of it."""
        if await asyncio.to_thread(api_key_login):
            return usage_read.api_key_usage(await self._account())
        body = await probe.usage(self._launcher, self.binary(), env=await self._probe_env())
        return usage_read.from_cli(body, account=await self._account())

    async def _account(self) -> str | None:
        return await asyncio.to_thread(account_fingerprint, self.claude_home, Path.home())

    def _guard_for(self, account: str | None) -> UsageGuard:
        return self._guards.setdefault(account, UsageGuard())

    # ── sessions ─────────────────────────────────────────────────────────

    async def open(self, spec: SessionSpec, host: Host, *, session_id: str) -> ClaudeSession:
        if not _SESSION_ID.fullmatch(session_id):
            raise RuntimeFailure("spec_refused", f"not a session id: {session_id!r} (letters, digits, _ and -)")
        report = self.check(spec)
        native_id = spec.resume if spec.resume and not spec.fork else str(uuid.uuid4())
        rules = ()
        if spec.permissions.mode in REVIEWED_BY_HOST:
            rules = credential_ask_rules(Path.home(), quirq_state_dir(), AGY_TOKEN_FILE.expanduser())
        session = ClaudeSession(session_id=session_id, native_id=native_id, spec=spec, report=report, host=host,
                                binary=self.binary(), folder=run_dir() / session_id, claude_home=self.claude_home,
                                guard=self._guard_for(await self._account()), credential_rules=rules)
        await session.start(resume=spec.resume)
        if session.cli_version:
            self._cli_version = session.cli_version
        return session

    # ── claude's own files ───────────────────────────────────────────────

    async def list_sessions(self, *, cwd: str | None = None, limit: int = 50) -> list[SessionInfo]:
        return await asyncio.to_thread(transcript.list_sessions, self.claude_home, cwd=cwd, limit=limit)

    async def read_session(self, native_id: str, *, after: str | None = None, limit: int = 50) -> TranscriptPage:
        return await asyncio.to_thread(transcript.read_session, self.claude_home, native_id, after=after,
                                       limit=limit)

    async def list_runs(self, native_id: str) -> list[RunInfo]:
        return await asyncio.to_thread(transcript.list_runs, self.claude_home, native_id)

    async def read_run(self, native_id: str, run_id: str, *, after: str | None = None,
                       limit: int = 50) -> TranscriptPage:
        return await asyncio.to_thread(transcript.read_run, self.claude_home, native_id, run_id, after=after,
                                       limit=limit)


def _mtime_ns(binary: str) -> int:
    path = shutil.which(binary) or binary
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return 0


#: The row for claude's own choice of model (what runs with no ``--model``).
DEFAULT_MODEL = "default"


def _models(raw: object) -> list[ModelInfo]:
    """claude's ``initialize`` model rows. A claude that says per model
    whether it supports effort (``supportsEffort``, 2.1.301) leaves it out
    of a model that has none (Haiku 4.5): that model takes no effort. One
    that never says marks every model as taking effort.

    Each family is one of claude's own aliases (``opus``, ``sonnet``, …: a
    row whose ``resolvedModel`` is another id), and the alias is the model
    named for it; a pinned id joins the family its name carries
    (``claude-opus-4-8``). ``default`` is in none: it is no choice of model.
    A row's ``description`` says what the model is for ("Fastest for quick
    answers")."""
    rows = [e for e in raw if isinstance(e, dict) and isinstance(e.get("value"), str)] if isinstance(raw, list) else []
    says = any("supportsEffort" in e for e in rows)
    aliases = [e["value"] for e in rows if e["value"] != DEFAULT_MODEL
               and isinstance(e.get("resolvedModel"), str) and e["resolvedModel"] != e["value"]]
    out = []
    for entry in rows:
        efforts = entry.get("supportedEffortLevels") if isinstance(entry.get("supportedEffortLevels"), list) else []
        efforts = tuple(dict.fromkeys(e for e in efforts if isinstance(e, str) and e))
        description = entry.get("description")
        out.append(ModelInfo(id=entry["value"], name=entry.get("displayName") or entry["value"],
                             effort_options=EffortOption.plain(*efforts),
                             is_default=entry["value"] == DEFAULT_MODEL, cli_choice=entry["value"] == DEFAULT_MODEL,
                             takes_effort=not says or entry.get("supportsEffort") is True or bool(efforts),
                             family=_family(entry["value"], aliases), family_default=entry["value"] in aliases,
                             description=description if isinstance(description, str) and description else None))
    return out


def _family(model_id: str, aliases: list[str]) -> str | None:
    """The alias ``model_id`` is, or the first whose name is a part of its
    id; None for ``default`` and for an id no alias names."""
    if model_id in aliases:
        return model_id
    return next((a for a in aliases if a in model_id.split("-")), None)


_RUNTIME: ClaudeRuntime | None = None


def runtime() -> ClaudeRuntime:
    """The claude runtime: one per server, so its rate-limit guards (one per
    account) and model list are shared by every session."""
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = ClaudeRuntime()
    return _RUNTIME
