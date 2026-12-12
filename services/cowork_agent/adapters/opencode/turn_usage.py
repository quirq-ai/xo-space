"""Capability ``turn_usage``: at boot, a turn cut by a restart gets its tokens from OpenCode's own database."""
# Mid-turn OpenCode streams no token counts: they come in the prompt's result, which a cut turn never gets.

from __future__ import annotations

import json
from typing import Iterable

from services.cowork_agent.adapters.contract import TokenUsage
from services.cowork_agent.adapters.opencode import history

OWN_LINE = '{"xo.raw"'


def _session(msg: dict) -> str | None:
    for part in (msg.get("params"), msg.get("result")):
        if isinstance(part, dict) and isinstance(part.get("sessionId"), str):
            return part["sessionId"]
    return None


def _message(msg: dict, native: str) -> str | None:
    # a streamed chunk names the OpenCode message it belongs to ("<id>" or "<id>:reasoning:<n>")
    params = msg.get("params")
    update = params.get("update") if isinstance(params, dict) and params.get("sessionId") == native else None
    found = update.get("messageId") if isinstance(update, dict) else None
    return found.split(":", 1)[0] if isinstance(found, str) and found else None


def usage_of(lines: Iterable[str]) -> TokenUsage | None:
    native = first = None
    for line in lines:
        if not line.strip() or line.startswith(OWN_LINE):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue                      # a line cut by the crash
        if not isinstance(msg, dict):
            continue
        native = native or _session(msg)  # the root session's lines come first
        first = first or (native and _message(msg, native))
    if native is None:
        return None
    # the turn starts at the last prompt or turn end before its first message: a SIGTERM writes a turn end after it
    start = history.seq_of(native, first) if first else None
    return history.spent(native, history.last_seq(native, history.TURN_STARTS, before=start))
