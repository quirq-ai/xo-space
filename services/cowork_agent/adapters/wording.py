"""What a thread shows of a model's work, in the same words on every runtime."""

from __future__ import annotations

import json
import re

#: The longest title or step.
STEP_MAX = 80

_BOLD = re.compile(r"\*\*(.+?)\*\*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def one_line(text: str, limit: int = 200) -> str:
    """The first line, cut to ``limit`` characters."""
    line = " ".join(text.split("\n", 1)[0].split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _title(paragraph: str) -> str:
    """The paragraph's bold title (``**Reading the config**``), else its first sentence, on one line."""
    paragraph = paragraph.strip()
    bold = _BOLD.match(paragraph)
    return one_line(bold.group(1) if bold else _SENTENCE_END.split(paragraph, maxsplit=1)[0], STEP_MAX)


def step_title(text: str) -> str | None:
    """The live header: the title of the latest paragraph so far."""
    latest = text[text.rfind("\n\n") + 2:] if "\n\n" in text else text
    return _title(latest) if latest.strip() else None


def thinking_steps(text: str) -> tuple[str, ...]:
    """One line per paragraph."""
    return tuple(_title(p) for p in text.split("\n\n") if p.strip())


def retry_notice(status: int | None) -> str:
    """Why the CLI asks the model again, from the HTTP status of the request that failed."""
    if status == 429:
        why = "The model's rate limit was reached"
    elif status in (401, 403):
        why = "The model's service refused the sign-in"
    elif status is not None and status >= 500:
        why = "The model's service had an error"
    else:
        why = "The connection to the model broke"
    return f"{why}, trying again"


def api_message(text: str) -> str:
    """The message in an API's JSON error; any other text as it is."""
    try:
        return str(json.loads(text)["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return text
