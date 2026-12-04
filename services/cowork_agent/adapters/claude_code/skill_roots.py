"""claude_code's ``skill_roots`` capability: the folders Claude Code loads
skills from, ``<name>/SKILL.md`` in each.

The contract core reads (``services/cowork_agent/skill_inventory.py``):
``LABEL`` and ``roots(project) -> [(folder, level)]``, ``level`` being
``project``, ``user`` or ``system``; ``project`` is None when no project is
asked about.
"""

from __future__ import annotations

from pathlib import Path

from services.cowork_agent.adapters.claude_code.adapter import config_dir

LABEL = "Claude Code"


def roots(project: Path | None) -> list[tuple[Path, str]]:
    found = [((config_dir() or Path.home() / ".claude") / "skills", "user")]
    if project is not None:
        found.insert(0, (project / ".claude" / "skills", "project"))
    return found
