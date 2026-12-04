"""grok_build's ``skill_roots`` capability: the folders Grok Build loads
skills from, ``<name>/SKILL.md`` in each (contract:
``claude_code/skill_roots.py``).

Its own ``.grok/skills`` in a project and ``~/.grok/skills`` (``GROK_HOME``)
for every project; it also reads a project's Claude Code setup,
``.claude/skills`` among it (``runtime``'s ``config_globs``).
"""

from __future__ import annotations

import os
from pathlib import Path

LABEL = "Grok Build"


def roots(project: Path | None) -> list[tuple[Path, str]]:
    found = [(Path(os.environ.get("GROK_HOME") or "~/.grok").expanduser() / "skills", "user")]
    if project is not None:
        found[:0] = [(project / ".grok" / "skills", "project"), (project / ".claude" / "skills", "project")]
    return found
