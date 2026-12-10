"""`opencode acp` over stdio: the agy fake's builders, plus what OpenCode sends differently."""

from __future__ import annotations

from typing import Any

from tests.fakes.agy.acp import call, done, prompt, say, think, update  # noqa: F401

VERSION = "2.5.0"
SID = "ses_root"


def permission(call_id: str, *, sid: str = SID, name: str = "shell", args: dict[str, Any] | None = None) -> dict[str, Any]:
    options = [{"optionId": "once", "name": "Allow once", "kind": "allow_once"},
               {"optionId": "reject", "name": "Reject", "kind": "reject_once"}]
    return {"sessionId": sid, "options": options,
            "toolCall": {"toolCallId": call_id, "name": name, "rawInput": args or {"command": "ls"}}}
