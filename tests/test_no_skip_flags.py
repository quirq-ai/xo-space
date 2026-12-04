"""ch 15 §8: no session XO starts runs with a CLI's skip or bypass flag,
except the one the owner chose by name: the "Dangerously Skip" permission
mode (``bypass``), which on agy is its own launch flag.

Each runtime's argv is checked on every preset and every plain-chat mode in
``tests/test_storm_presets.py``, and agy's flag only in ``bypass`` in
``tests/test_agy_wire.py`` (``test_agy_bypass_launch_flag``). This scans the
source: since PR 19 removed today's flagged chat path and Connect Antigravity
moved to agy's own ``agy acp --login``, no skip flag is written anywhere but
``ALLOWED``, and no manifest declares the posture any more. Claude and Codex
reach ``bypass`` through a mode value (``bypassPermissions``,
``approvalPolicy "never"``), never a flag, so they need no entry."""

from __future__ import annotations

import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
         "--dangerously-bypass-approvals-and-sandbox", "dangerously_skip_permissions",
         "dangerously_bypass_approvals_and_sandbox")
SKIPPED = {".git", "venv", ".venv", "node_modules", "__pycache__", "tests", "docs"}
SUFFIXES = {".py", ".json", ".sh", ".toml", ".yaml", ".yml", ".js", ".ts", ".md"}


def sources() -> list[Path]:
    found = []
    for path in REPO.rglob("*"):
        rel = path.relative_to(REPO)
        if rel.parts and rel.parts[0] in SKIPPED or any(p in SKIPPED for p in rel.parts):
            continue
        if path.is_file() and path.suffix in SUFFIXES:
            found.append(rel)
    return found


#: The sanctioned namings, held exactly: (file, flag) → how many times. agy's
#: Skip is a process flag with no ACP mode, so its launch argv (print and ACP)
#: adds it for ``bypass`` alone, and its feature list names it as the mechanism.
ALLOWED = {
    ("services/cowork_agent/adapters/antigravity/runtime/argv.py", "--dangerously-skip-permissions"): 2,
    ("services/cowork_agent/adapters/antigravity/runtime/support.py", "--dangerously-skip-permissions"): 1,
}


class NoSkipFlagTests(unittest.TestCase):
    def test_no_source_names_a_skip_flag(self) -> None:
        found: dict[tuple[str, str], int] = {}
        for rel in sources():
            text = (REPO / rel).read_text(encoding="utf-8", errors="replace")
            for flag in FLAGS:
                # A longer flag contains a shorter one ("--allow-dangerously-..."): count each spelling once.
                count = text.count(flag) - sum(text.count(other) for other in FLAGS if other != flag and flag in other)
                if count:
                    found[(str(rel), flag)] = count
        self.assertEqual(found, ALLOWED)


if __name__ == "__main__":
    unittest.main()
