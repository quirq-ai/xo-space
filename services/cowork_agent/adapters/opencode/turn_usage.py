"""Capability ``turn_usage``: at boot, a turn cut by a restart gets its tokens from OpenCode's own database."""
# Mid-turn OpenCode streams no token counts: they come in the prompt's result, which a cut turn never gets.

from __future__ import annotations

import json
from typing import Iterable

from services.cowork_agent.adapters.contract import TokenUsage
from services.cowork_agent.adapters.opencode import history

OWN_LINE = '{"xo.raw"'
TURN_STARTS = ("user", "idle")      # a turn's steps follow its prompt, or the previous turn's end


def _session(msg: dict) -> str | None:
    for part in (msg.get("params"), msg.get("result")):
        if isinstance(part, dict) and isinstance(part.get("sessionId"), str):
            return part["sessionId"]
    return None


def usage_of(lines: Iterable[str]) -> TokenUsage | None:
    native = None
    for line in lines:
        if not line.strip() or line.startswith(OWN_LINE):
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue                      # a line cut by the crash
        if isinstance(msg, dict) and (found := _session(msg)):
            native = native or found      # the root session's lines come first; a sub-agent's name it as a child
    if native is None:
        return None
    return history.spent(native, history.last_seq(native, TURN_STARTS))
