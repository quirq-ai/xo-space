"""Project and Space usage from stored telemetry and native adapter observations.

Native contributions use the same session index, augment counters, and observed
event types as these pages historically displayed. Composite keys identify
session links on both surfaces.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import cached_property
from typing import Optional

from services.cowork_agent.adapters.loader import try_load_capability
from services.telemetry import combine
from services.telemetry.project_events import rollup
from . import _native_usage_views as native_views

from fastapi import HTTPException, Response
from pydantic_core import to_json

from routers.cowork_agent.bff._visualizer_models import (
    SessionCostSummary,
    SessionListItem,
    SessionListResponse,
    UsageAnalyticsResponse,
    UsageSummaryCardResponse,
)
from routers.cowork_agent.bff._visualizer_presenter import zero_filled_dates
from services import telemetry

#: Fields the usage service's summaries carry that these screens' wire shape doesn't.
_NOT_ON_THE_WIRE = ("dailyMessageCounts", "latency")


class Scope:
    """One project's sessions (``project_id``) or every project's (None), over the
    session index ``rows`` (``{composite key: row}``; a Space row carries ``_project_id``)."""

    def __init__(self, project_id: Optional[str], rows: dict[str, dict]) -> None:
        native_runtimes = {r.name for r in telemetry.runtimes() if not r.served}
        placed = telemetry.project_sessions(project_id)
        self.keys: dict[str, str] = {}
        self.projects: dict[str, Optional[str]] = {native: pid for (_rt, native), pid in placed.items()}
        self.workspace = project_id is None
        self.index_rows = {key: {**row, "_project_id": row.get("_project_id") or project_id}
                           for key, row in rows.items()}
        self.readers = {}
        self.native_links = {}
        also = set()
        for key, row in rows.items():
            native, backend = row.get("nativeSessionId"), row.get("backend")
            if not isinstance(native, str) or not native:
                continue
            self.keys.setdefault(native, key)
            self.projects.setdefault(native, row.get("_project_id") or project_id)
            if isinstance(backend, str) and backend in native_runtimes:
                if backend not in self.readers:
                    module = try_load_capability("usage", agent=backend)
                    self.readers[backend] = getattr(module, "project_usage", None)
                if self.readers[backend] is None:
                    also.add((backend, native))
                else:
                    self.native_links[key] = row.get("_project_id") or project_id
        self.usage = telemetry.usage(keep=set(placed) | also, narrow=project_id is not None)

    @cached_property
    def native_rows(self):
        # Session identity comes from the index even before any usage is recorded.
        stored = self.usage.recorded_sessions()
        stored_ids = Counter(native for _, native in stored)
        indexed_ids = Counter(row.get("nativeSessionId") for row in self.index_rows.values())
        links = dict(self.native_links)
        for key, row in self.index_rows.items():
            native = row.get("nativeSessionId")
            # Older indexes can lack/stale their backend field. Prefer the composite
            # key's runtime; use ID alone only when both sides are unambiguous.
            recorded = ((row.get("backend"), native) in stored or (key.split(":", 1)[0], native) in stored
                        or (stored_ids[native] == 1 and indexed_ids[native] == 1))
            if not recorded and key not in self.native_links:
                links[key] = row["_project_id"]
        return {key: self.index_rows[key] for key in links}

    def native_card(self, days):
        cutoff = datetime.now(timezone.utc) - timedelta(days=30 if days > 7 else 7)
        total = 0
        for backend, reader in self.readers.items():
            if reader is not None:
                rows = {k: r for k, r in self.native_rows.items() if r.get("backend") == backend}
                total += sum(tokens for _, (last, tokens) in reader.observed(rows, headline=True)
                             if last >= cutoff)
        return native_views.card(self.native_rows, total, days)

    @cached_property
    def native_stats(self):
        parts = []
        for backend, reader in self.readers.items():
            if reader is not None:
                rows = {k: r for k, r in self.native_rows.items() if r.get("backend") == backend}
                for native, result in reader.observed(rows):
                    parts.append((native, result, getattr(reader, "provider_for_model", None)))
        return rollup(parts)

    def key(self, native: Optional[str]) -> str:
        return self.keys.get(native or "", native or "")


def _window(days: Optional[int], start: Optional[str], end: Optional[str], default_days: int) -> dict:
    if start or end:
        return {"start": start, "end": end, "tz": "utc"}
    return {"days": days or default_days, "tz": "utc"}


def _fit(summary: dict, scope: Scope) -> dict:
    """A service summary in these screens' shape: composite keys, no extra fields."""
    for k in _NOT_ON_THE_WIRE:
        summary.pop(k, None)
    summary["sessionCount"] = summary.get("sessionCount")
    summary["sessionFile"] = summary.get("sessionFile") or ""
    if summary.get("sessionId") not in (None, "all"):
        summary["sessionId"] = scope.key(summary["sessionId"])
    summary["sessions"] = [_fit(s, scope) for s in summary["sessions"]] if summary.get("sessions") is not None else None
    return summary


def summary_card(scope: Scope, days: int) -> UsageSummaryCardResponse:
    if scope.native_rows and not scope.usage.keep:
        return scope.native_card(days)
    card = scope.usage.summary_card(window={"days": days, "tz": "utc"}, breakdown=False)
    if scope.native_rows:
        other = scope.native_card(days)
        card = combine.add_card(card, other.model_dump())
    have = {row["date"]: row for row in card.get("dailyCost") or []}
    daily = [have.get(d) or {"date": d, "cost": 0.0, "tokens": 0, "messages": 0} for d in zero_filled_dates(days)]
    return UsageSummaryCardResponse(**{**card, "days": days, "dailyCost": daily})


def analytics(scope: Scope, days: Optional[int], start: Optional[str], end: Optional[str]) -> UsageAnalyticsResponse:
    if scope.native_rows and not scope.usage.keep:
        return native_views.analytics(scope.native_rows, scope.native_stats, days or 5)
    result = scope.usage.analytics(window=_window(days, start, end, 5), breakdown=False)
    if scope.native_rows:
        other = native_views.analytics(scope.native_rows, scope.native_stats, days or 5)
        result = combine.add_analytics(result, other.model_dump())
    answer = UsageAnalyticsResponse(**result)
    # Preserve the project/Space chart shape even when no records match.
    missing = [field for field in ("costAndTokens", "messages", "performance") if not getattr(answer, field)]
    if missing:
        empty = native_views.analytics({}, {}, days or 5)
        for field in missing:
            setattr(answer, field, getattr(empty, field))
    return answer


def sessions(scope: Scope, *, agent_id: Optional[str] = None, with_project: bool = False) -> SessionListResponse:
    items = []
    for row in scope.usage.list_sessions().get("sessions") or []:
        key = scope.key(row.get("sessionId"))
        if agent_id:
            parts = key.split(":")       # "<backend>:<agent_id>:<surface>:<8hex>"
            if len(parts) < 2 or parts[1] != agent_id:
                continue
        items.append(SessionListItem(
            sessionId=key, sessionFile=row.get("sessionFile") or "", messageCount=row.get("messageCount") or 0,
            totalTokens=row.get("totalTokens") or 0, totalCost=row.get("totalCost") or 0.0,
            firstActivity=row.get("firstActivity"), lastActivity=row.get("lastActivity"),
            projectId=scope.projects.get(row.get("sessionId") or "") if with_project else None))
    for key, row in scope.native_rows.items():
        if agent_id and key.split(":")[1:2] != [agent_id]:
            continue
        items.append(native_views.list_item(key, row, project_id=row["_project_id"] if with_project else None))
    items.sort(key=lambda s: s.lastActivity or 0, reverse=True)
    return SessionListResponse(agentId=agent_id if not with_project else None, count=len(items), sessions=items)


def summary(scope: Scope, days: Optional[int], start: Optional[str], end: Optional[str]) -> Response:
    """The page's answer as JSON: a SessionCostSummary, written out once."""
    window = _window(days, start, end, 30)
    result = scope.usage.summary(window=window, detail=False) if scope.usage.keep else {"error": "no sessions"}
    out = None if "error" in result else _fit(result, scope)
    if scope.native_rows or out is None:
        other = native_views.summary(scope.native_rows, scope.native_stats, days or 30, scope.workspace).model_dump()
        out = other if out is None else combine.add_summary(out, other)
    if scope.workspace:
        out["sessionId"] = "all-projects"
    return Response(to_json({k: v for k, v in out.items() if k not in _NOT_ON_THE_WIRE}), media_type="application/json")


def one_session(scope: Scope, native: str) -> SessionCostSummary:
    key = scope.key(native)
    if key in scope.native_rows:
        return native_views.session(key, scope.native_rows[key], scope.native_stats, scope.workspace)
    found = scope.usage.get_session(native)
    if found is None or "error" in found:
        raise HTTPException(status_code=404, detail={"code": "session_not_found", "message": "Session not found."})
    return SessionCostSummary(**_fit(found, scope))


def dashboard(scope: Scope, days: int) -> dict:
    """UsageStats (``/api/usage``'s shape), session rows by composite key."""
    if scope.native_rows and not scope.usage.keep:
        return native_views.dashboard(scope.native_rows, scope.native_stats, days)
    stats = scope.usage.dashboard(window={"days": days, "tz": "utc"})
    for row in stats.get("by_session") or []:
        row["session_id"] = scope.key(row.get("session_id"))
    if scope.native_rows:
        other = native_views.dashboard(scope.native_rows, scope.native_stats, days)
        session_runtimes = {s["session_id"]: s.get("runtime") for s in stats["by_session"]}
        session_runtimes.update((k, r["backend"]) for k, r in scope.native_rows.items())
        merged = combine.merge_dashboards([("", stats), ("", other)])
        for row in merged["by_session"]:
            row["runtime"] = session_runtimes.get(row["session_id"])
        return merged
    return stats
