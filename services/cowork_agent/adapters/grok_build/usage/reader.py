"""
Grok Build's usage: where it lives and how it counts. The usage service
(``services/telemetry``) reads it through this module only.

Where: one folder per session, ``$GROK_HOME/sessions/<encoded-cwd>/<id>/``, holding
Grok's usage ledger ``usage.json`` (what ``grok usage <id>`` prints), its update log
``updates.jsonl`` and ``summary.json`` (title, fork parent, creation time). The ledger
is rewritten in place, so a session is read whole whenever any of the three changes.

How it counts (per Grok's docs, ``docs/user-guide/17-sessions.md``, ``14-headless-mode.md``):
- a model call is one model's usage in one ledger turn (``modelUsage``, else the turn
  itself under ``primaryModelId``), dated by the turn's ``endedAt``. A turn that
  ended with no usage record (cancelled, failed) has no call, never zero tokens;
- ``inputTokens`` is the full prompt (cache hits included): fresh input is
  ``inputTokens - cachedReadTokens - cacheCreationTokens``; ``outputTokens``
  includes ``reasoningTokens``;
- a ledger includes history a resume or fork copied in, so a call's id is the turn's
  end time, number and model: the copy has the same id and counts once, in the session
  it came from (the fork's ancestor that was running when the turn ended);
- a turn's usage includes the sub-agents that finished in it, so a sub-agent's own
  session (listed under its parent's ``subagents/``) is not read;
- a sent message is a run of ``user_message_chunk`` updates (its time only); a fork's
  updates from before it was created are its parent's;
- cost: what Grok reported (``costUsdTicks``, 10**10 per USD); a turn without it has
  an unknown cost, never a free one.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from services.cowork_agent.adapters.grok_build.history import summaries
from services.telemetry.records import Call, Prompt, Session

READ = "whole"

RUNTIME = {
    "label": "Grok Build", "provider": "xai", "cost": "reported", "order": 10,
    "config": {
        "vendor": "xai", "path_env": "GROK_HOME", "path_default": "~/.grok", "path_kind": "dir",
        "path_label": "Grok Build home", "collects": ["Sessions, models, tokens and cost"],
        "never": "No prompt text stored",
    },
}

TICKS_PER_USD = 10 ** 10
_USAGE = "usage.json"
_UPDATES = "updates.jsonl"
_SUMMARY = "summary.json"


def source_identity(path: str) -> str:
    return Path(path).parent.name


def discover() -> list[str]:
    """Each top-level session's ledger, or its update log while it has none yet."""
    found = list(summaries())
    children = {meta.parent.name for _, folder in found for meta in (folder / "subagents").glob("*/meta.json")}
    out: list[str] = []
    for _summary, folder in found:
        if folder.name in children:
            continue
        for name in (_USAGE, _UPDATES):
            if (folder / name).is_file():
                out.append(str(folder / name))
                break
    return sorted(out)


def stamp(path: str) -> tuple:
    """The session's ledger, update log and summary."""
    folder = Path(path).parent
    out: list = []
    for name in (_USAGE, _UPDATES, _SUMMARY):
        try:
            st = os.stat(folder / name)
            out.append((st.st_ino, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((0, 0, 0))
    return tuple(out)


def _int(record: dict, key: str) -> int:
    value = record.get(key)
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


_FRACTION = re.compile(r"(\.\d{6})\d+")


def _time(at: object) -> Optional[datetime]:
    """``2026-11-27T09:26:04.507116371+00:00`` (nanoseconds) as an aware datetime."""
    if not isinstance(at, str) or not at:
        return None
    try:
        moment = datetime.fromisoformat(_FRACTION.sub(r"\1", at.replace("Z", "+00:00")))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _prompts(updates: Path, since: Optional[datetime]) -> Iterator[float]:
    """When each prompt was sent: a run of ``user_message_chunk`` updates is one."""
    in_prompt = False
    floor = since.timestamp() if since else None
    try:
        stream = updates.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with stream:
        for line in stream:
            if '"sessionUpdate"' not in line:
                continue
            try:
                row = json.loads(line)
                kind = row["params"]["update"]["sessionUpdate"]
            except (ValueError, KeyError, TypeError):
                continue
            at = row.get("timestamp")
            if not isinstance(at, (int, float)) or isinstance(at, bool) or (floor is not None and at < floor):
                in_prompt = kind == "user_message_chunk"
                continue
            if kind == "user_message_chunk" and not in_prompt:
                yield float(at)
            in_prompt = kind == "user_message_chunk"


def _models(turn: dict) -> Iterator[tuple[str, dict]]:
    """(model, its usage) for each model a turn used."""
    models = turn.get("modelUsage")
    if isinstance(models, dict) and models:
        for model, usage in models.items():
            if isinstance(usage, dict):
                yield str(model), usage
        return
    yield str(turn.get("primaryModelId") or "grok"), turn


def _origin(folder: Path, summary: dict) -> Callable[[datetime], Optional[str]]:
    """For a fork: which ancestor a turn that ended at a given time was copied from."""
    chain: list[tuple[Optional[datetime], str]] = []      # (created, id), nearest ancestor first
    parent, seen = summary.get("parent_session_id"), {folder.name}
    while isinstance(parent, str) and parent and parent not in seen:
        seen.add(parent)
        found = next(iter(folder.parent.parent.glob(f"*/{parent}/{_SUMMARY}")), None)
        data = _json(found) if found else {}
        chain.append((_time(data.get("created_at")), parent))
        parent = data.get("parent_session_id")
    created = _time(summary.get("created_at"))

    def of(ended: datetime) -> Optional[str]:
        if created is None or ended >= created:
            return None                                     # the session's own turn
        for started, ancestor in chain:
            if started is None or ended >= started:
                return ancestor
        return chain[-1][1] if chain else None
    return of


def read_whole(path: str) -> Iterator:
    """A session's usage records."""
    folder = Path(path).parent
    session = folder.name
    summary = _json(folder / _SUMMARY)
    info = summary.get("info") if isinstance(summary.get("info"), dict) else {}
    title = summary.get("generated_title") or summary.get("session_summary")
    yield Session(session=session, name=session,
                  project=info.get("cwd") if isinstance(info.get("cwd"), str) else None,
                  title=title[:80] if isinstance(title, str) and title else None)
    since = _time(summary.get("created_at")) if summary.get("parent_session_id") else None
    for at in _prompts(folder / _UPDATES, since):
        yield Prompt(session=session, at=_iso(at))
    origin = _origin(folder, summary) if summary.get("parent_session_id") else (lambda _ended: None)
    turns = _json(folder / _USAGE).get("turns")
    for turn in turns if isinstance(turns, list) else ():
        ended = _time(turn.get("endedAt")) if isinstance(turn, dict) else None
        if ended is None:
            continue
        for model, usage in _models(turn):
            cache_read, cache_write = _int(usage, "cachedReadTokens"), _int(usage, "cacheCreationTokens")
            ticks = usage.get("costUsdTicks")
            known = isinstance(ticks, (int, float)) and not isinstance(ticks, bool) and ticks >= 0
            yield Call(session=session, at=ended.isoformat(), model=model,
                       fresh=max(0, _int(usage, "inputTokens") - cache_read - cache_write),
                       output=_int(usage, "outputTokens"), cache_read=cache_read, cache_write=cache_write,
                       id=f"{turn.get('endedAt')}|{turn.get('turnNumber')}|{model}",
                       cost=ticks / TICKS_PER_USD if known else None, origin=origin(ended))
