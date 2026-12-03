"""
Claude Code's usage: where it lives and how it counts. The usage service
(``services/telemetry``) reads it through this module only.

Where: every transcript under ``~/.claude/projects/<encoded cwd>/`` (``CLAUDE_PROJECTS_DIR``):
``<session>.jsonl``, and a sub-agent's ``<session>/subagents/**/<agent>.jsonl``, whose
session is ``<session>/<agent>``. Transcripts only grow, so they are read line by line.

How it counts:
- a model call is an ``assistant`` record with ``usage`` (not a ``<synthetic>`` one,
  which Claude Code writes itself for an API error); a streamed reply's records share
  its ``message.id``: the first one's input and cache figures, the largest output;
- input is ``input_tokens`` (not from the cache), with ``cache_read_input_tokens`` and
  ``cache_creation_input_tokens`` (split into 5-minute and 1-hour writes when given);
- a message sent to the session is a ``user`` record with text a person (or XO) wrote,
  not a tool result, a meta record, a compaction summary, a sub-agent's prompt or text
  Claude Code adds itself (``_CLI_TEXT``);
- a fork names the session it copied from (``session_id`` beside its own ``sessionId``);
- cost is estimated from ``config/agents/claude_code/model_pricing.json`` (from argus-code 0.6.0, MIT License, Copyright (c)
  the argus-code authors), by model without its date suffix.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Optional

from services.telemetry.pricing import table, estimate

PRICING = table("claude_code")
PRICES = PRICING.data
from services.telemetry.records import Call, Prompt, Session, Tool, ToolResult


def _projects_root() -> Path:
    return Path(os.getenv("CLAUDE_PROJECTS_DIR", os.path.expanduser("~/.claude/projects")))


def _user_text(msg: dict) -> str:
    """A user record's text: its string content, or its first non-empty text block."""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = (block.get("text") or "").strip()
                if text:
                    return text
    return ""


#: Text Claude Code puts in a user record itself: an interruption marker, a
#: background task's notice, a reminder, a local command's output.
_CLI_TEXT = ("[Request interrupted", "<task-notification", "<system-reminder", "<local-command-stdout",
             "<local-command-caveat")


def _sent(record: dict, msg: dict) -> bool:
    """A user record is a message sent to the session (by a person, or by XO
    for them) when it carries text Claude Code didn't add itself: not a meta
    record (an image's caption, a reminder), a compaction summary, a sub-agent's
    prompt from its parent (``isSidechain``), or one of ``_CLI_TEXT``. A tool
    result carries no text."""
    if record.get("isMeta") or record.get("isCompactSummary") or record.get("isSidechain"):
        return False
    text = _user_text(msg)
    return bool(text) and not text.startswith(_CLI_TEXT)


def _title(record: dict) -> str:
    msg = record.get("message", {}) or {}
    if record.get("type") != "user" or not msg or not _sent(record, msg):
        return ""
    text = _user_text(msg)
    return text[:80] + ("..." if len(text) > 80 else "")


def _call_usage(msg: dict) -> dict:
    """A model call's usage, or {} for none: a ``<synthetic>`` record is one
    Claude Code wrote itself (an API error's message), with no call behind it."""
    if msg.get("model") == "<synthetic>":
        return {}
    usage = msg.get("usage")
    return usage if isinstance(usage, dict) else {}


def _session_of(path: str) -> str:
    """A transcript's session: its name, or for a sub-agent's (under
    ``<session>/subagents/``), ``<session>/<its own name>``."""
    parts = Path(path).parts
    stem = parts[-1][: -len(".jsonl")] if parts and parts[-1].endswith(".jsonl") else (parts[-1] if parts else "")
    if "subagents" in parts[:-1]:
        i = len(parts) - 2 - parts[:-1][::-1].index("subagents")
        return f"{parts[i - 1]}/{stem}"
    return stem


# ─────────────────────────────────────────────────────────────────────────────
# The usage service's contract (services/telemetry/runtimes.py)
# ─────────────────────────────────────────────────────────────────────────────

READ = "lines"
RUNTIME = {
    "label": "Claude Code", "provider": "anthropic", "cost": "estimated", "pricing": PRICES["version"], "order": 100,
    "config": {
        "vendor": "anthropic", "path_env": "CLAUDE_PROJECTS_DIR", "path_default": "~/.claude/projects",
        "path_kind": "dir", "path_label": "Claude Code transcripts",
        "collects": ["Sessions and turns", "Token usage", "Tool calls"], "never": "No prompt text stored",
    },
}


def discover() -> list[str]:
    """Every transcript: each project folder's sessions, then their sub-agents'."""
    root = _projects_root()
    if not root.is_dir():
        return []
    out: list[str] = []
    for proj in sorted(root.iterdir()):
        if not proj.is_dir() or proj.name.startswith("."):
            continue
        subs: list[str] = []
        for entry in sorted(os.scandir(proj), key=lambda e: e.name):
            if entry.name.endswith(".jsonl") and entry.is_file():
                out.append(entry.path)
            elif entry.is_dir() and os.path.isdir(os.path.join(entry.path, "subagents")):
                subs += sorted(str(f) for f in Path(entry.path, "subagents").rglob("*.jsonl") if f.is_file())
        out += subs
    return out


def _count(usage: dict, key: str) -> Optional[int]:
    value = usage.get(key, 0)
    if value is None:
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def read_lines(path: str, lines: list[bytes], state: dict) -> Iterator:
    """A transcript's new lines as usage records. ``state`` keeps what an earlier
    read of the file already said about its session."""
    session = _session_of(path)
    sub = "/" in session
    if not state.get("named"):
        state["named"] = True
        yield Session(session=session, name=os.path.basename(path))
    for raw in lines:
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        msg = record.get("message")
        if not isinstance(msg, dict) or not msg:
            continue
        rtype, at = record.get("type"), record.get("timestamp")
        if not state.get("facts") and isinstance(record.get("cwd"), str):
            state["facts"] = True
            yield Session(session=session, project=record["cwd"], version=record.get("version") or None)
        elif isinstance(record.get("version"), str) and record["version"] != state.get("version"):
            yield Session(session=session, version=record["version"])
        if isinstance(record.get("version"), str):
            state["version"] = record["version"]
        if rtype == "user":
            if _sent(record, msg):
                if not sub and not state.get("titled"):
                    state["titled"] = True
                    yield Session(session=session, title=_title(record))
                uuid = record.get("uuid")
                yield Prompt(session=session, at=at, id=uuid if isinstance(uuid, str) and uuid else None)
            content = msg.get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    yield ToolResult(session=session, id=block["tool_use_id"], error=block.get("is_error") in (True, "true"))
            continue
        if rtype != "assistant":
            continue
        usage = _call_usage(msg)
        if not usage:
            continue
        fresh, output = _count(usage, "input_tokens"), _count(usage, "output_tokens")
        cache_read, cache_write = _count(usage, "cache_read_input_tokens"), _count(usage, "cache_creation_input_tokens")
        if None in (fresh, output, cache_read, cache_write):
            continue
        split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else None
        msg_id = msg.get("id") if isinstance(msg.get("id"), str) and msg.get("id") else None
        origin = record.get("session_id")
        yield Call(
            session=session, at=at, id=msg_id, model=_model(msg.get("model")), provider="anthropic",
            fresh=fresh, output=output, cache_read=cache_read, cache_write=cache_write,
            cache_write_5m=_count(split, "ephemeral_5m_input_tokens") if split else None,
            cache_write_1h=_count(split, "ephemeral_1h_input_tokens") if split else None,
            stop=msg.get("stop_reason"),
            origin=origin if isinstance(origin, str) and origin and origin != record.get("sessionId") else None,
        )
        content = msg.get("content")
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                name = block.get("name") or ""
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                kind = tool_input.get("subagent_type") if name in ("Task", "Agent") else None
                yield Tool(session=session, id=block["id"], at=at, name=name, call=msg_id,
                           input_size=len(json.dumps(tool_input, separators=(",", ":"))),
                           subagent=kind if isinstance(kind, str) else None)


_DATED = re.compile(r"-(\d{8})$")


def _model(model: object) -> str:
    """A model's name without the date suffix (``claude-opus-4-5-20251101`` → ``claude-opus-4-5``)."""
    return _DATED.sub("", model) if isinstance(model, str) and model else "claude"


def price(call: Call) -> Optional[float]:
    return estimate(PRICING, call, call.model)
