"""codex's ``skill_roots`` capability: the folders codex loads skills from,
``<name>/SKILL.md`` in each (contract: ``claude_code/skill_roots.py``).

The machine's folders are ``runtime/tools.skill_roots``, the same ones
codex's own skill reads are allowed from, so the two can't drift; its
bundled skills sit in ``skills/.system``.
"""

from __future__ import annotations

from pathlib import Path

from services.cowork_agent.adapters.codex.paths import codex_home
from services.cowork_agent.adapters.codex.runtime.tools import skill_roots

LABEL = "Codex"


def roots(project: Path | None) -> list[tuple[Path, str]]:
    home = codex_home()
    found = [(root, "user") for root in skill_roots(home)]
    found.append((home / "skills" / ".system", "system"))
    if project is not None:
        found.insert(0, (project / ".agents" / "skills", "project"))
    return found
