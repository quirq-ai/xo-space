"""OpenCode permission rules for a session's mode."""

from __future__ import annotations

from services.cowork_agent.adapters.contract import REVIEWED_BY_HOST

CODE_MODE_BUILTINS = ("automation_*", "opencode_session_move", "opencode_worktree_*", "generate_image",
                      "generate_video", "classify")


def rules(mode: str) -> list[dict[str, str]]:
    if mode not in REVIEWED_BY_HOST:
        return []
    ask = {"action": "*", "resource": "*", "effect": "ask"}
    return [ask] + [{"action": name, "resource": "*", "effect": "deny"} for name in CODE_MODE_BUILTINS]
