"""The folders OpenCode loads skills from, ``<name>/SKILL.md`` in each."""

from __future__ import annotations

from pathlib import Path

LABEL = "OpenCode"


def roots(project: Path | None) -> list[tuple[Path, str]]:
    user = [(Path("~/.config/opencode/skills").expanduser(), "user"), (Path("~/.claude/skills").expanduser(), "user")]
    if project is None:
        return user
    return [(project / folder / "skills", "project") for folder in (".opencode", ".claude", ".agents")] + user
