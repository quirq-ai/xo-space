"""XO's own words around a model's work, the same on every runtime."""

from __future__ import annotations

import json
import re

#: The longest title or step.
STEP_MAX = 80

_BOLD = re.compile(r"\*\*(.+?)(?:\*\*|\*?$)|\*{1,2}$")      # also one still being written
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def one_line(text: str, limit: int = 200) -> str:
    """The first line, cut to ``limit`` characters."""
    line = " ".join(text.split("\n", 1)[0].split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _title(paragraph: str) -> str:
    """The paragraph's bold title (``**Reading the config**``), else its first sentence, on one line."""
    paragraph = paragraph.strip()
    bold = _BOLD.match(paragraph)
    return one_line(bold.group(1) or "" if bold else _SENTENCE_END.split(paragraph, maxsplit=1)[0], STEP_MAX)


def step_title(text: str) -> str | None:
    """The live header: the title of the latest paragraph so far."""
    latest = text[text.rfind("\n\n") + 2:] if "\n\n" in text else text
    return _title(latest) or None


def thinking_steps(text: str) -> tuple[str, ...]:
    """One line per paragraph."""
    return tuple(title for p in text.split("\n\n") if (title := _title(p)))


def run_line(command: str) -> str:
    """What an approval asks for a command: its first line, marked where more lines follow."""
    first, _, more = command.strip().partition("\n")
    return f"run `{one_line(f'{first} …' if more.strip() else first)}`"


def unread(text: str) -> str:
    """A message that joined a turn which ended before its model read it, as it goes with the next one."""
    return f"[Sent to you during your last turn, which ended before you could read it:]\n\n{text}"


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
