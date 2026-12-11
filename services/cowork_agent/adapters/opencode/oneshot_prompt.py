"""Capability ``oneshot_prompt``: one tool-free OpenCode completion (thread summaries).

``opencode run --standalone --format json`` in an empty temp folder, with the prompt on stdin. Its own server
reads a temp HOME, config and state folder, so none of the person's config, MCP servers, plugins, instructions
or ~/.claude files load and their last-used model stays as it was; the config denies every tool. Logins and the
model list come from the real data and cache folders. A title is given, so OpenCode's title agent makes no
second call, and the session is deleted afterwards.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from services.cowork_agent.adapters.contract import (
    Launcher,
    OneshotRequest,
    OneshotResult,
    RuntimeFailure,
    SupportItem,
    SupportReport,
    TokenUsage,
)
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.opencode import local_models, model_servers
from services.cowork_agent.adapters.opencode.lifecycle import find_binary
from services.cowork_agent.adapters.opencode.runtime import OpencodeRuntime
from services.cowork_agent.adapters.opencode.runtime.config import write_config
from services.cowork_agent.adapters.opencode.runtime.env import FLAGS, known_env

KILL_GRACE_S = 2.0
DELETE_TIMEOUT_S = 15
TITLE = "XO summary"
DENY_ALL = [{"action": "*", "resource": "*", "effect": "deny"}]
SCHEMA_NOTE = "\n\nReply with only a JSON object, no code fence, that matches this JSON schema:\n{schema}"
_FENCE = re.compile(r"^```[a-zA-Z]*\s*\n(.*?)\n?```$", re.S)
#: Set once a live run showed a tool call refused and one model call only; until then core never picks it.
VERIFIED = False


def build_argv(binary: str, req: OneshotRequest, last_used: str | None = None) -> list[str]:
    # with a temp state folder OpenCode would pick a model of its own: the person's last-used one is named instead
    argv = [binary, "run", "--standalone", "--format", "json", "--title", TITLE, "--archived"]
    model = req.model or last_used
    if model:
        argv += ["--model", f"{model}#{req.effort}" if req.effort else model]
    return argv


def oneshot_config() -> dict[str, Any]:
    config: dict[str, Any] = {"update": "disable", "share": "disabled", "permissions": DENY_ALL,
                              "mcp": {"servers": {}}}
    servers = model_servers.saved()
    if servers:
        config["providers"] = {s["provider_id"]: local_models.provider(s) for s in servers}
    return config


def oneshot_env(folder: Path) -> dict[str, str]:
    home = Path.home()
    real = {"XDG_DATA_HOME": os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share"),
            "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME") or str(home / ".cache")}
    for name in ("home", "state"):
        (folder / name).mkdir()
    write_config(folder / "config" / "opencode", oneshot_config(), isolated=False)     # $XDG_CONFIG_HOME/opencode
    return {**base_env(names=known_env()), **model_servers.keys(), **FLAGS, **real, "HOME": str(folder / "home"),
            "XDG_CONFIG_HOME": str(folder / "config"), "XDG_STATE_HOME": str(folder / "state"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}


class OpencodeOneshot:
    def check(self) -> SupportReport:
        return SupportReport(items=(
            SupportItem(feature="isolation", support="native" if VERIFIED else "emulated", enforced_by="cli",
                        mechanism="opencode run --standalone with a temp HOME, config and state, every tool denied, "
                                  "in an empty folder; the session is deleted after",
                        note="no tools, no project, none of the person's config, MCP servers or instructions"),
            SupportItem(feature="output_schema", support="emulated", enforced_by="prompt",
                        mechanism="the schema in the prompt, the JSON reply parsed")))

    async def complete(self, req: OneshotRequest, launcher: Launcher) -> OneshotResult:
        binary = find_binary()
        with tempfile.TemporaryDirectory(prefix="xo-opencode-oneshot-") as root:
            env = await asyncio.to_thread(oneshot_env, Path(root))
            work = Path(root) / "work"
            work.mkdir()
            prompt = req.prompt + (SCHEMA_NOTE.format(schema=json.dumps(req.output_schema))
                                   if req.output_schema is not None else "")
            try:
                argv = build_argv(binary, req, await asyncio.to_thread(OpencodeRuntime.last_used))
                handle = await launcher.spawn(argv, cwd=str(work), env=env, label="opencode oneshot")
            except OSError as exc:
                raise RuntimeFailure("cli_missing", f"OpenCode can't be started ({binary}: {exc.strerror or exc})") from exc
            try:
                code, lines = await asyncio.wait_for(_run(handle, prompt), req.timeout_s)
            except asyncio.TimeoutError as exc:
                raise RuntimeFailure("timeout", f"OpenCode didn't answer within {req.timeout_s:g} s",
                                     retryable=True) from exc
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise RuntimeFailure("process_died", "OpenCode exited before reading the prompt") from exc
            finally:
                await handle.terminate(KILL_GRACE_S)
            session, answer = result(code, lines, structured=req.output_schema is not None)
            if session:
                await _delete(launcher, binary, session, str(work), env)
        return answer


async def _run(handle: Any, prompt: str) -> tuple[int, list[bytes]]:
    await handle.write(prompt.encode("utf-8"))
    await handle.close_stdin()
    lines = [line async for line in handle.lines()]
    return await handle.wait(), lines


async def _delete(launcher: Launcher, binary: str, session: str, cwd: str, env: dict[str, str]) -> None:
    # no transcript is kept: a failed delete leaves only an archived session, so it never fails the answer
    argv = [binary, "session", "delete", "--standalone", session]
    with contextlib.suppress(OSError, asyncio.TimeoutError, RuntimeFailure):
        handle = await launcher.spawn(argv, cwd=cwd, env=env, label="opencode oneshot delete")
        try:
            await asyncio.wait_for(handle.wait(), DELETE_TIMEOUT_S)
        finally:
            await handle.terminate(KILL_GRACE_S)


def result(code: int, lines: list[bytes], *, structured: bool) -> tuple[str | None, OneshotResult]:
    """``opencode run --format json``'s events: the last message's text is the answer, each step its tokens."""
    session, failure, last = None, None, None
    texts: dict[str, list[str]] = {}
    usage = TokenUsage()
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        session = session or (event.get("sessionID") if isinstance(event.get("sessionID"), str) else None)
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        kind = event.get("type")
        if kind == "text" and isinstance(part.get("text"), str):
            last = part.get("messageID")
            texts.setdefault(last, []).append(part["text"])
        elif kind == "step_finish" and isinstance(part.get("tokens"), dict):
            usage = _add(usage, part["tokens"], part.get("cost"))
        elif kind == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            failure = error.get("message") or error.get("type") or "error"
            if error.get("type") == "provider.free-limit" or error.get("status") == 429:
                raise RuntimeFailure("rate_limited", f"OpenCode: {failure}"[:300], retryable=True)
    if failure is not None or code != 0:
        raise RuntimeFailure("protocol", f"OpenCode reported an error (exit {code}): {(failure or 'no answer')[:300]}")
    if last is None:
        raise RuntimeFailure("protocol", f"OpenCode printed no answer (exit {code})")
    text = _unfenced("".join(texts[last]).strip())
    parsed = None
    if structured:
        with contextlib.suppress(ValueError):
            parsed = json.loads(text)
    return session, OneshotResult(text=text, structured=parsed, usage=usage)


def _unfenced(text: str) -> str:
    found = _FENCE.match(text)
    return found.group(1).strip() if found else text


def _add(usage: TokenUsage, tokens: dict[str, Any], cost: object) -> TokenUsage:
    # OpenCode's input is the fresh input only, its cache apart
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    spent = cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return TokenUsage(input=usage.input + _int(tokens.get("input")), output=usage.output + _int(tokens.get("output")),
                      cache_read=usage.cache_read + _int(cache.get("read")),
                      cache_write=usage.cache_write + _int(cache.get("write")),
                      reasoning=usage.reasoning + _int(tokens.get("reasoning")),
                      cost_usd=usage.cost_usd if spent is None else (usage.cost_usd or 0) + spent)


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def oneshot() -> OpencodeOneshot:
    return OpencodeOneshot()
