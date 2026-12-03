"""The Sessions view: every runtime's sessions at once.

Unlike chat/session-message routes, Space is a host-level observability view:
it should show all locally available runtimes at once: those the usage service
reads (:func:`services.telemetry.sessions`, described by each adapter's
``usage.RUNTIME``). Each one's payload is validated here before the merge.
A figure a source doesn't know is given as ``null`` and stays ``null``
(an absent one still reads as 0, as it always has): unknown is never shown as
zero, and the merged totals say whether they are complete. A source listed in
``QUIRQ_TELEMETRY_DISABLED`` is reported but never read.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

from services import telemetry


class SessionTelemetryUnavailable(RuntimeError):
    """Raised only when no discovered telemetry provider can be read."""


# Last logged reason per unavailable provider. The watcher rebuilds this view
# every few seconds, and a runtime that is simply not installed (no Codex
# state DB, say) would otherwise repeat the identical warning for
# the life of the process. Log a reason once; a changed reason or a recovery
# is news and logs again. Setup → Intelligence layer shows the live
# state of every source, so the log does not need to.
_unavailable_reasons: dict[str, str] = {}


def _note_provider_unavailable(provider: str, reason: str) -> None:
    if _unavailable_reasons.get(provider) == reason:
        return
    _unavailable_reasons[provider] = reason
    print(
        f"⚠️ session telemetry provider {provider} unavailable ({reason}) "
        "— logged once until it changes; see Setup → Intelligence layer"
    )


def _note_provider_available(provider: str) -> None:
    if _unavailable_reasons.pop(provider, None) is not None:
        print(f"✅ session telemetry provider {provider} available again")


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _known_int(value: Any) -> int | None:
    """A total's count, ``None`` when the provider says it is unknown."""
    return None if value is None else int(_number(value))


def _source_shell(provider: str) -> dict:
    return {"id": provider, "label": provider.replace("_", " ").title()}


def _non_negative_number(
    provider: str,
    path: str,
    value: Any,
    *,
    default: int | float = 0,
) -> int | float:
    """Return a JSON-safe telemetry number or reject the provider payload."""
    item = default if value is None else value
    return _checked(provider, path, item)


def _checked(provider: str, path: str, item: Any) -> int | float:
    if (
        isinstance(item, bool)
        or not isinstance(item, (int, float))
        or not math.isfinite(float(item))
        or item < 0
    ):
        raise TypeError(f"{provider} telemetry {path} must be a finite non-negative number")
    return item


def _figure(provider: str, path: str, row: dict, key: str) -> int | float | None:
    """A row's figure: ``null`` when the provider says it is unknown, 0 when it
    leaves it out (the legacy default), else a checked number."""
    if key in row and row[key] is None:
        return None
    return _non_negative_number(provider, path, row.get(key))


def _sum_known(values: list) -> int | float | None:
    return None if any(value is None for value in values) else sum(values)


def _normalize_row_numbers(provider: str, field: str, index: int, row: dict) -> None:
    """Validate numeric row contracts while filling legacy-compatible defaults."""
    prefix = f"{field}[{index}]"
    if field == "sessions":
        row["turns"] = _non_negative_number(provider, f"{prefix}.turns", row.get("turns"))
        for key in ("fresh", "output", "cache_read", "cache_write", "unclassified", "cost"):
            row[key] = _figure(provider, f"{prefix}.{key}", row, key)
        if row.get("duration_sec") is not None:
            row["duration_sec"] = _non_negative_number(
                provider, f"{prefix}.duration_sec", row["duration_sec"]
            )
        if row.get("tokens") is None:
            row["tokens"] = _sum_known([
                row[key]
                for key in (
                    "fresh", "output", "cache_read", "cache_write", "unclassified"
                )
            ])
        else:
            row["tokens"] = _non_negative_number(
                provider, f"{prefix}.tokens", row["tokens"]
            )
        for key in ("own_tokens", "total_tokens"):
            if row.get(key) is None:
                row[key] = row["tokens"]
            else:
                row[key] = _non_negative_number(
                    provider, f"{prefix}.{key}", row[key]
                )
        if row["tokens"] is None:
            row["tokens_known"] = False

        nested_contracts = {
            "tools": ("calls", "errors"),
            "subagents": ("tokens", "unclassified", "cost", "turns"),
        }
        for nested_field, numeric_fields in nested_contracts.items():
            nested_rows = row.get(nested_field) or []
            if not isinstance(nested_rows, list) or not all(
                isinstance(item, dict) for item in nested_rows
            ):
                raise TypeError(
                    f"{provider} telemetry {prefix}.{nested_field} "
                    "must be an object list"
                )
            copied_nested = [dict(item) for item in nested_rows]
            for nested_index, item in enumerate(copied_nested):
                for key in numeric_fields:
                    path = f"{prefix}.{nested_field}[{nested_index}].{key}"
                    item[key] = (_figure(provider, path, item, key) if nested_field == "subagents"
                                 else _non_negative_number(provider, path, item.get(key)))
                if nested_field == "subagents":
                    for key in ("own_tokens", "total_tokens"):
                        if item.get(key) is None:
                            item[key] = item["tokens"]
                        else:
                            item[key] = _non_negative_number(
                                provider,
                                f"{prefix}.{nested_field}[{nested_index}].{key}",
                                item[key],
                            )
            row[nested_field] = copied_nested
        return

    numeric_fields = {
        "daily_models": ("tokens", "unclassified", "cost"),
        "daily_sessions": ("tokens", "unclassified", "cost"),
        "daily_tools": ("calls", "errors"),
    }[field]
    for key in numeric_fields:
        row[key] = (_non_negative_number(provider, f"{prefix}.{key}", row.get(key))
                    if field == "daily_tools" else _figure(provider, f"{prefix}.{key}", row, key))


def _validate_contribution(provider: str, value: Any) -> dict:
    """Copy and validate one provider payload before it enters the merge.

    Keeping all contract checks inside each provider's isolated block ensures
    one malformed payload cannot make healthy providers fail later during
    sorting or JSON serialization.
    """
    if not isinstance(value, dict):
        raise TypeError(f"{provider} telemetry collector returned non-object")

    contribution = dict(value)

    source_value = contribution.get("source") or {}
    if not isinstance(source_value, dict):
        raise TypeError(f"{provider} telemetry source metadata must be an object")
    source = _source_shell(provider)
    source.update(source_value)
    if not isinstance(source.get("id"), str) or not source["id"].strip():
        raise TypeError(f"{provider} telemetry source id must be a non-empty string")
    if not isinstance(source.get("label"), str) or not source["label"].strip():
        raise TypeError(f"{provider} telemetry source label must be a non-empty string")
    contribution["source"] = source

    meta = contribution.get("meta") or {}
    if not isinstance(meta, dict):
        raise TypeError(f"{provider} telemetry meta must be an object")
    contribution["meta"] = dict(meta)

    totals = contribution.get("totals") or {}
    if not isinstance(totals, dict):
        raise TypeError(f"{provider} telemetry totals must be an object")
    totals = dict(totals)
    for key in ("sessions", "tokens", "cost_usd"):
        item = totals.get(key, 0)
        if item is None and key != "sessions":
            continue    # unknown, said so
        if (
            isinstance(item, bool)
            or not isinstance(item, (int, float))
            or not math.isfinite(float(item))
            or item < 0
        ):
            raise TypeError(
                f"{provider} telemetry total {key!r} must be a finite non-negative number"
            )
    contribution["totals"] = totals

    priority = contribution.get("meta_priority", 0)
    if isinstance(priority, bool) or not isinstance(priority, (int, float)):
        raise TypeError(f"{provider} telemetry meta_priority must be numeric")
    contribution["meta_priority"] = int(priority)

    project_keys = contribution.get("project_keys") or []
    if not isinstance(project_keys, list) or not all(
        isinstance(key, str) for key in project_keys
    ):
        raise TypeError(f"{provider} telemetry project_keys must be a string list")
    contribution["project_keys"] = list(project_keys)

    sort_fields = {
        "sessions": ("started_at",),
        "daily_models": ("day", "agent", "model"),
        "daily_sessions": ("day", "agent", "session_id"),
        "daily_tools": ("day", "agent", "name"),
    }
    for field, string_fields in sort_fields.items():
        rows = contribution.get(field) or []
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) for row in rows
        ):
            raise TypeError(f"{provider} telemetry {field} must be an object list")
        copied_rows = [dict(row) for row in rows]
        for index, row in enumerate(copied_rows):
            for key in string_fields:
                item = row.get(key)
                if item is not None and not isinstance(item, str):
                    raise TypeError(
                        f"{provider} telemetry {field}[{index}].{key} "
                        "must be a string or null"
                    )
            _normalize_row_numbers(provider, field, index, row)
        contribution[field] = copied_rows

    # Catch non-JSON values and NaN/Infinity while the provider is still inside
    # its failure boundary. FastAPI's JSONResponse would otherwise fail after
    # all healthy contributions had already been merged.
    json.dumps(contribution, allow_nan=False)
    return contribution


def _not_installed(rt) -> str | None:
    """Why a runtime with no sessions is unavailable: its data location isn't there."""
    config = rt.config or {}
    env = str(config.get("path_env") or "").strip()
    where = ((os.getenv(env) or "").strip() if env else "") or str(config.get("path_default") or "").strip()
    if where and not Path(where).expanduser().exists():
        return f"{rt.label} data not found at {where}" + (f" (set {env} to change)" if env else "")
    return None


def _sources():
    """``(provider, source shell, cost status, contribution, error)`` per runtime the usage
    service reads (no contribution and no error: switched off)."""
    try:
        rows = telemetry.sessions()
    except Exception as exc:  # the service itself failed: each of its runtimes says so
        rows = [(rt, None, f"usage service: {type(exc).__name__}: {exc}") for rt in telemetry.runtimes() if rt.served]
    for rt, contribution, error in rows:
        if contribution is not None and not (contribution.get("totals") or {}).get("sessions"):
            error = _not_installed(rt) or error
        yield rt.name, {"id": rt.name, "label": rt.label}, rt.cost, contribution, error


def build_session_telemetry() -> dict:
    contributions: list[dict] = []
    source_status: list[dict] = []

    for provider, shell, cost_status, value, error in _sources():
        try:
            if error is not None:
                raise RuntimeError(error)
            if value is None:
                # Switched off in the Configure page: listed so the UI can
                # show and re-enable it, but never read.
                source_status.append({
                    **shell,
                    "status": "disabled",
                    "available": False,
                    "cost_status": cost_status,
                    "message": "Collection is turned off for this source.",
                })
                _note_provider_available(provider)
                continue
            contribution = _validate_contribution(provider, value)
            source = {**shell, **contribution["source"]}
            totals = contribution.get("totals") or {}
            source.update({
                "status": "available",
                "available": True,
                "session_count": int(_number(totals.get("sessions"))),
                "token_count": _known_int(totals.get("tokens")),
            })
            contribution["source"] = source
            contributions.append(contribution)
            source_status.append(source)
            _note_provider_available(provider)
        except Exception as exc:
            _note_provider_unavailable(provider, str(exc))
            source_status.append({
                **shell,
                "status": "unavailable",
                "available": False,
                "cost_status": cost_status,
                "message": "Telemetry source unavailable.",
                # The provider's own explanation (a local path, never data),
                # so the Configure page can say what to fix.
                "reason": str(exc),
            })

    if not contributions:
        raise SessionTelemetryUnavailable("No session telemetry source is available.")

    primary = max(
        contributions,
        key=lambda item: int(item.get("meta_priority") or 0),
    )
    meta = dict(primary.get("meta") or {})
    meta["generated_at"] = datetime.now(timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )
    meta["sources"] = source_status

    sessions: list[dict] = []
    daily_models: list[dict] = []
    daily_sessions: list[dict] = []
    daily_tools: list[dict] = []
    project_keys: set[str] = set()
    sessions_by_agent: dict[str, int] = {}
    tokens_by_agent: dict[str, int | None] = {}
    tokens_partial = False
    cost_partial = False
    cost_by_agent: dict[str, float | None] = {}

    for contribution in contributions:
        source = contribution["source"]
        source_id = str(source["id"])
        totals = contribution.get("totals") or {}
        sessions_by_agent[source_id] = int(_number(totals.get("sessions")))
        tokens_by_agent[source_id] = _known_int(totals.get("tokens"))
        tokens_partial |= totals.get("tokens_complete") is False
        cost_partial |= totals.get("cost_complete") is False
        cost_by_agent[source_id] = None if totals.get("cost_usd", 0) is None else _number(totals.get("cost_usd"))
        sessions.extend(contribution.get("sessions") or [])
        daily_models.extend(contribution.get("daily_models") or [])
        daily_sessions.extend(contribution.get("daily_sessions") or [])
        daily_tools.extend(contribution.get("daily_tools") or [])
        project_keys.update(str(key) for key in contribution.get("project_keys") or [])

    sessions.sort(key=lambda row: row.get("started_at") or "", reverse=True)
    daily_models.sort(
        key=lambda row: (row.get("day") or "", row.get("agent") or "",
                         row.get("model") or "")
    )
    daily_sessions.sort(
        key=lambda row: (row.get("day") or "", row.get("agent") or "",
                         row.get("session_id") or "")
    )
    daily_tools.sort(
        key=lambda row: (row.get("day") or "", row.get("agent") or "",
                         row.get("name") or "")
    )

    costs_complete = all(
        source.get("cost_status") != "unavailable"
        for source in source_status
        if source.get("available")
    )
    return {
        "meta": meta,
        "totals": {
            "sessions": sum(sessions_by_agent.values()),
            # Known figures only; ``tokens_complete`` says whether a source's are unknown.
            "tokens": sum(value for value in tokens_by_agent.values() if value is not None),
            "cost_usd": sum(value for value in cost_by_agent.values() if value is not None),
            "projects": len(project_keys),
            "sessions_by_agent": sessions_by_agent,
            "tokens_by_agent": tokens_by_agent,
            "cost_by_agent": cost_by_agent,
            "cost_complete": costs_complete and None not in cost_by_agent.values() and not cost_partial,
            "tokens_complete": None not in tokens_by_agent.values() and not tokens_partial,
        },
        "daily_models": daily_models,
        "daily_sessions": daily_sessions,
        "sessions": sessions,
        "daily_tools": daily_tools,
    }
