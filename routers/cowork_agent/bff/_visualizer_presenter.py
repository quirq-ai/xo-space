"""Shared presentation helpers for the visualizer BFF routers (project and workspace
scope): query errors, the UTC day list, and the timeline's event types.

Everything here is a pure function of its arguments (no scope, no I/O). Usage
figures come from the usage service (``_usage_views``).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import HTTPException

logger = logging.getLogger(__name__)


# ── small shared utilities ────────────────────────────────────────────────────


def bad_query(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "invalid_query", "message": message},
    )


def check_dates(start: Optional[str], end: Optional[str]) -> None:
    try:
        if start:
            datetime.strptime(start, "%Y-%m-%d")
        if end:
            datetime.strptime(end, "%Y-%m-%d")
    except ValueError as exc:
        raise bad_query("start / end must be YYYY-MM-DD") from exc


def zero_filled_dates(days: int) -> list[str]:
    today = datetime.now(timezone.utc)
    return [
        (today - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        for i in range(days)
    ]


def _declared_timeline_types() -> frozenset[str]:
    """Every event type ``timeline.schema.json`` declares a branch for."""
    schema_path = (
        Path(__file__).resolve().parents[3]
        / "services" / "cowork_agent" / "visualizer" / "schema"
        / "timeline.schema.json"
    )
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except Exception:  # pragma: no cover - a packaging accident, not a branch
        logger.warning("timeline.schema.json unreadable; ?types= will reject all")
        return frozenset()

    definitions = schema.get("definitions") or {}
    found: set[str] = set()
    for branch in schema.get("oneOf") or []:
        ref = branch.get("$ref", "") if isinstance(branch, dict) else ""
        node = definitions.get(ref.rsplit("/", 1)[-1]) if ref else branch
        if not isinstance(node, dict):
            continue
        const = ((node.get("properties") or {}).get("type") or {}).get("const")
        if isinstance(const, str) and const:
            found.add(const)
    return frozenset(found)


TIMELINE_TYPES = _declared_timeline_types()


def parse_types_param(types: Optional[str]) -> Optional[frozenset]:
    if types is None:
        return None
    requested = {t.strip() for t in types.split(",") if t.strip()}
    unknown = requested - TIMELINE_TYPES
    if unknown:
        raise bad_query(f"unknown timeline type(s): {sorted(unknown)}")
    return frozenset(requested)
