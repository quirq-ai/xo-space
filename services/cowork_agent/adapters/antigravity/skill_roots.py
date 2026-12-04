"""antigravity's ``skill_roots`` capability: the folders agy loads skills
from, ``<name>/SKILL.md`` in each (contract: ``claude_code/skill_roots.py``).

From Antigravity's skills docs: a workspace's ``.agents/skills`` (and the
older ``.agent/skills``), and for every workspace ``~/.gemini/config/skills``
(shared with the app), plus the CLI's own ``~/.gemini/antigravity-cli/skills``
and ``~/.gemini/skills``.
"""

from __future__ import annotations

from pathlib import Path

from services.cowork_agent.adapters.antigravity.runtime.env import agy_home, config_root

LABEL = "Antigravity"


def roots(project: Path | None) -> list[tuple[Path, str]]:
    found = [(config_root() / "skills", "user"), (agy_home() / "skills", "user"),
             (config_root().parent / "skills", "user")]
    if project is not None:
        found[:0] = [(project / ".agents" / "skills", "project"), (project / ".agent" / "skills", "project")]
    return found
