"""A model's thinking as the thread shows it: a title while it streams, one line per step when it is done."""

from __future__ import annotations

import re

#: The longest title or step.
STEP_MAX = 80

_BOLD = re.compile(r"\*\*(.+?)\*\*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _title(paragraph: str) -> str:
    """The paragraph's bold title (``**Reading the config**``), else its first sentence, on one line."""
    paragraph = paragraph.strip()
    bold = _BOLD.match(paragraph)
    text = bold.group(1) if bold else _SENTENCE_END.split(paragraph, maxsplit=1)[0]
    line = " ".join(text.split("\n", 1)[0].split())
    return line if len(line) <= STEP_MAX else line[:STEP_MAX - 1] + "…"


def step_title(text: str) -> str | None:
    """The live header: the title of the latest paragraph so far."""
    latest = text[text.rfind("\n\n") + 2:] if "\n\n" in text else text
    return _title(latest) if latest.strip() else None


def thinking_steps(text: str) -> tuple[str, ...]:
    """One line per paragraph."""
    return tuple(_title(p) for p in text.split("\n\n") if p.strip())
