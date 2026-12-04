"""Usage for the Space (``/api/usage/*``) and each runtime by name.

Every view answers every runtime's usage on this machine as one, from the usage
service (``services.telemetry``); session rows of the dashboard gain a ``runtime``
label. ``/api/chat/runtimes/{name}/usage/*`` answers that runtime's alone.
"""

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from routers.runtime_scope import PREFIX, installed_runtime, unsupported
from services import telemetry

_routes = APIRouter()


def _usage(request: Request) -> Any:
    """The usage of the runtime the path names, else of every runtime."""
    name = request.path_params.get("name")
    if name:
        try:
            return telemetry.runtime_views(name, session_id=request.path_params.get("session_id"))
        except LookupError:
            raise unsupported(name, "usage")
    usage = telemetry.usage()
    if not usage.served and not usage.own:
        raise HTTPException(status_code=501, detail="no usage module for any runtime")
    return usage


def _window_from_query(days: Optional[int], start: Optional[str],
                       end: Optional[str], tz: str) -> dict:
    """Translate HTTP query params into the uniform module window shape.

    Explicit ``start`` + ``end`` take precedence; otherwise ``days``
    (default 30) becomes a rolling gateway-aligned window.
    """
    if start or end:
        if not (start and end):
            raise HTTPException(400, "start and end must be passed together")
        return {"start": start, "end": end, "tz": tz}
    return {"days": days if days is not None else 30, "tz": tz}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@_routes.get("/usage")
def usage_dashboard(
    days: int = Query(30, description="Number of days to include (default 30)"),
    tz: Optional[str] = Query(None, description="Day-bucket timezone: 'local' (default, host TZ) or 'utc'."),
    usage: telemetry.Usage = Depends(_usage),
):
    """Aggregated UsageStats for every runtime (or the named one). The shape
    the frontend Settings → Usage tab consumes."""
    days = max(1, min(days, 365))
    tz_resolved = tz if tz in ("local", "utc") else "local"
    return usage.dashboard(window={"days": days, "tz": tz_resolved})


@_routes.get("/usage/analytics")
def usage_analytics(
    days: Optional[int] = Query(None, description="Limit to last N days"),
    start: Optional[str] = Query(None, description="Start date (YYYY-MM-DD)"),
    end: Optional[str] = Query(None, description="End date (YYYY-MM-DD)"),
    tz: str = Query("local", description="Day-bucket timezone: 'local' or 'utc'"),
    usage: telemetry.Usage = Depends(_usage),
):
    """Time-series dashboard payload: stat cards + per-day cost/tokens +
    per-day messages + per-day performance + per-tool counts + per-model totals."""
    return usage.analytics(window=_window_from_query(days, start, end, tz))


@_routes.get("/usage/summary")
def usage_summary(
    days: Optional[int] = Query(None, description="Limit to last N days"),
    start: Optional[str] = Query(None, description="Start date (YYYY-MM-DD)"),
    end: Optional[str] = Query(None, description="End date (YYYY-MM-DD)"),
    tz: str = Query("local", description="Day-bucket timezone: 'local' or 'utc'"),
    usage: telemetry.Usage = Depends(_usage),
):
    """Aggregated SessionCostSummary across all sessions in the window, plus
    per-session sub-summaries in ``sessions[]``."""
    return usage.summary(window=_window_from_query(days, start, end, tz))


@_routes.get("/usage/summary/card")
def usage_summary_card(
    days: int = Query(5, description="Number of days to include (default 5)"),
    tz: str = Query("local", description="Day-bucket timezone: 'local' or 'utc'"),
    usage: telemetry.Usage = Depends(_usage),
):
    """Lightweight headline card: totals + per-day cost/tokens/assistant-msgs."""
    return usage.summary_card(window={"days": days, "tz": tz})


@_routes.get("/usage/sessions")
def usage_sessions(usage: telemetry.Usage = Depends(_usage)):
    """List every discovered session with basic metadata.
    ``messageCount`` is assistant-only (preserved legacy contract)."""
    return usage.list_sessions()


@_routes.get("/usage/sessions/{session_id}")
def usage_session(
    session_id: str,
    start: Optional[str] = Query(None, description="Start date (YYYY-MM-DD)"),
    end: Optional[str] = Query(None, description="End date (YYYY-MM-DD)"),
    tz: str = Query("local", description="Day-bucket timezone: 'local' or 'utc'"),
    usage: telemetry.Usage = Depends(_usage),
):
    """Detailed SessionCostSummary for one session, optionally windowed."""
    window = None
    if start or end:
        window = _window_from_query(None, start, end, tz)
    result = usage.get_session(session_id, window=window)
    if result is None:
        raise HTTPException(404, f"Session {session_id} not found")
    return result


router = APIRouter(tags=["usage"])
router.include_router(_routes, prefix="/api")
router.include_router(_routes, prefix=PREFIX, dependencies=[Depends(installed_runtime)])
