"""What a runtime's reader hands the usage service: the same five records for every runtime.

A runtime's ``adapters/<name>/usage/`` turns its own files into these; the service
stores them and builds every view from them, so no view knows a runtime's format.

``session`` is the runtime's own session id. A sub-agent's session (a session another
started, whose usage the parent's views include) is ``"<parent id>/<own id>"``.
Times are ISO 8601 with a zone (``...Z`` or ``+hh:mm``); a record whose time can't be
read is left out, since no window could place it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Union

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(slots=True)
class Session:
    """Facts about a session. A field left None keeps what was known before."""
    session: str
    project: Optional[str] = None      # the folder it ran in
    version: Optional[str] = None      # the CLI's version
    title: Optional[str] = None        # the first message a person sent, shortened
    name: Optional[str] = None         # the file it is kept in, as the usage views name it


@dataclass(slots=True)
class Prompt:
    """A message sent to the session by a person (or by XO for them)."""
    session: str
    at: str
    id: Optional[str] = None           # the same message copied into another file has the same id


@dataclass(slots=True)
class Call:
    """One model call. The same call reported again (a streamed reply's parts) has the same
    ``id``: the first report's figures stand, except output, which is the largest reported."""
    session: str
    at: str
    model: str
    fresh: int                         # input tokens not read from the cache
    output: int
    cache_read: int = 0
    cache_write: int = 0
    cache_write_5m: Optional[int] = None
    cache_write_1h: Optional[int] = None
    id: Optional[str] = None
    cost: Optional[float] = None       # what the runtime reported it cost, if it does
    stop: Optional[str] = None         # why the reply ended (an error, a limit, the end)
    origin: Optional[str] = None       # the session this call was copied from, if the copy says so
    provider: Optional[str] = None


@dataclass(slots=True)
class Tool:
    """A tool call a model call made. Reported again (its end, or once its model call is
    known), the first report's name and time stand; a model call or an error is added."""
    session: str
    id: str
    at: str
    name: str
    call: Optional[str] = None         # the model call's id
    input_size: int = 0
    subagent: Optional[str] = None     # the kind of sub-agent it started, for an agent tool
    error: bool = False


@dataclass(slots=True)
class ToolResult:
    """A tool call's outcome, reported after it."""
    session: str
    id: str
    error: bool


Record = Union[Session, Prompt, Call, Tool, ToolResult]


def micros(at: object) -> Optional[int]:
    """Microseconds since the epoch of an ISO 8601 time with a zone, else None."""
    if not isinstance(at, str) or not at:
        return None
    try:
        moment = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return (moment - _EPOCH) // _MICRO


_MICRO = datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=timezone.utc) - _EPOCH


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def check(record: Record) -> Optional[str]:
    """Why a record can't be stored, or None. A runtime's reader that breaks the contract
    is reported once per file by the service, not silently counted wrong."""
    if not isinstance(record, (Session, Prompt, Call, Tool, ToolResult)):
        return f"not a usage record: {type(record).__name__}"
    if not isinstance(record.session, str) or not record.session:
        return "no session"
    if isinstance(record, Call):
        for name in ("fresh", "output", "cache_read", "cache_write"):
            if not _count(getattr(record, name)):
                return f"{name} is not a token count"
        for name in ("cache_write_5m", "cache_write_1h"):
            if getattr(record, name) is not None and not _count(getattr(record, name)):
                return f"{name} is not a token count"
        if not isinstance(record.model, str) or not record.model:
            return "no model"
        if record.cost is not None and (not isinstance(record.cost, (int, float)) or record.cost < 0):
            return "cost is not an amount"
    if isinstance(record, (Tool, ToolResult)) and (not isinstance(record.id, str) or not record.id):
        return "no tool call id"
    return None
