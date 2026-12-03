"""Every runtime's usage as one answer, for every usage view.

The runtimes the service reads are answered together from the store, so a view's
figures (percentiles, a call counted once) are computed over all of them at once.
A runtime that answers its views itself (``READ`` absent) has its answer added in,
unchanged. The dashboard (``/api/usage``) and the daily sync add up each runtime's
own answer: those were always per runtime, labelled.

A runtime that fails is logged and left out so one broken runtime can't blank the
others' usage; only when every runtime fails is the failure raised. The daily sync
is the exception: a day sent without one runtime's share would go out short, so any
failure fails it.
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from services.cowork_agent.adapters import usage_common as uc
from services.cowork_agent.registry.agent_registry import get_active_agent

from .runtimes import Runtime, _broken
from .store import Store
from .query import Totals

logger = logging.getLogger(__name__)

#: The field added to every dashboard session row: the runtime it came from.
RUNTIME_FIELD = "runtime"
#: A /usage/report day's cost fields, rounded after they are added up.
COST_FIELDS = ("total_cost", "input_cost", "output_cost", "cache_read_cost", "cache_write_cost")


def _space_agent_name() -> Optional[str]:
    """The Space's agent, listed first so its rows lead and its answer wins ties."""
    try:
        return get_active_agent().name
    except Exception:  # noqa: BLE001 - no resolvable agent only loses the ordering
        return None


# ── merge helpers: every helper copies; an answer is never changed ─────────────
def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _add(have: Any, value: Any) -> Any:
    """Two values of one field summed: numbers add, dicts add per key, anything else keeps the first."""
    if _number(have) and _number(value):
        return have + value
    if isinstance(have, dict) and isinstance(value, dict):
        out = dict(have)
        for key, item in value.items():
            out[key] = _add(out[key], item) if key in out else copy.deepcopy(item)
        return out
    return have


def _merge_rows(lists: Iterable[Optional[list]], key: tuple[str, ...]) -> list[dict]:
    """Rows sharing ``key`` collapse into one whose numbers are summed; first-seen order."""
    merged: dict[tuple, dict] = {}
    for rows in lists:
        for row in rows or []:
            k = tuple(row.get(field) for field in key)
            have = merged.get(k)
            if have is None:
                merged[k] = copy.deepcopy(row)
                continue
            for field, value in row.items():
                if field not in key:
                    have[field] = _add(have.get(field), value) if field in have else copy.deepcopy(value)
    return list(merged.values())


def _rounded(rows: list[dict], *fields: str, digits: int = 6) -> list[dict]:
    """Summed costs rounded: adding rounded floats leaves binary tails (0.1 + 0.2)."""
    for row in rows:
        for field in fields:
            if isinstance(row.get(field), float):
                row[field] = round(row[field], digits)
    return rows


def _by_date(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: r.get("date") or "")


def _weighted(parts: list[tuple[float, float]]) -> float:
    total = sum(weight for _value, weight in parts)
    return sum(value * weight for value, weight in parts) / total if total else 0


def _labelled(rows: Optional[list], name: Optional[str]) -> list:
    return [{RUNTIME_FIELD: name, **row} if name and isinstance(row, dict) else row for row in rows or []]


def _merge_response_time(stats: list[dict]) -> dict:
    """Seconds, ``{avg, median, p95, min, max, count}``. Median and p95 are count-weighted
    means of the runtimes' own (the union's can't be rebuilt from them)."""
    seen = [s for s in stats if (s.get("count") or 0) > 0]
    if not seen:
        return {"avg": 0, "median": 0, "p95": 0, "min": 0, "max": 0, "count": 0}
    out = {key: round(_weighted([(s.get(key) or 0, s["count"]) for s in seen]), 3) for key in ("avg", "median", "p95")}
    out["min"] = round(min(s.get("min") or 0 for s in seen), 3)
    out["max"] = round(max(s.get("max") or 0 for s in seen), 3)
    out["count"] = sum(s["count"] for s in seen)
    return out


def _has_usage(p: dict) -> bool:
    return bool(p.get("total_messages") or p.get("total_sessions") or p.get("total_cost")
                or any(_number(v) and v for v in (p.get("total_tokens") or {}).values()))


def merge_dashboards(answers: list[tuple[str, dict]]) -> dict:
    """Runtimes' dashboards as one: totals summed, per-day and per-model rows sharing a key
    collapsed, session rows labelled with their runtime. With no usage anywhere, the first
    answer (the Space's agent's); with usage in one runtime, its answer, labelled."""
    parts = [(name, p) for name, p in answers if isinstance(p, dict) and _has_usage(p)]
    if not parts:
        return answers[0][1]
    if len(parts) == 1:
        name, only = parts[0]
        return {**only, "by_session": _labelled(only.get("by_session"), name)}
    payloads = [p for _name, p in parts]
    tokens: dict = {}
    for p in payloads:
        tokens = _add(tokens, p.get("total_tokens") or {})
    total_sessions = sum(p.get("total_sessions") or 0 for p in payloads)
    flat = sum(tokens.get(k, 0) or 0 for k in ("input", "output", "reasoning"))
    response_time = _merge_response_time([p.get("response_time") or {} for p in payloads])
    by_model = _rounded(_merge_rows([p.get("by_model") for p in payloads], ("model_id", "provider_id")), "total_cost")
    by_model.sort(key=lambda m: m.get("message_count") or 0, reverse=True)
    by_session = [row for name, p in parts for row in _labelled(p.get("by_session"), name)]
    by_session.sort(key=lambda s: s.get("total_tokens") or 0, reverse=True)
    merged = {
        "total_cost": round(sum(p.get("total_cost") or 0 for p in payloads), 6),
        "total_tokens": tokens,
        "total_sessions": total_sessions,
        "total_messages": sum(p.get("total_messages") or 0 for p in payloads),
        "avg_tokens_per_session": round(flat / total_sessions, 2) if total_sessions else 0,
        "avg_response_time": response_time["avg"],
        "by_model": by_model,
        "by_session": by_session[:10],
        "daily": _rounded(_by_date(_merge_rows([p.get("daily") for p in payloads], ("date",))), "cost"),
        "response_time": response_time,
    }
    if any("unpriced_messages" in p for p in payloads):
        merged["unpriced_messages"] = sum(p.get("unpriced_messages") or 0 for p in payloads)
    if any(p.get("estimated_tokens") for p in payloads):
        merged["estimated_tokens"] = True          # some of the summed tokens are estimates
    return merged


def _sum_day(have: dict, day: dict) -> dict:
    """Two runtimes' records of one day (the /usage/report shape) added up."""
    rows = ("model_usage", "tool_usage")
    out = _add(have, {k: v for k, v in day.items() if k not in rows})
    out["model_usage"] = _rounded(_merge_rows([have.get("model_usage"), day.get("model_usage")],
                                              ("provider", "model")), "cost", digits=8)
    out["tool_usage"] = sorted(_merge_rows([have.get("tool_usage"), day.get("tool_usage")], ("name",)),
                               key=lambda t: -(t.get("count") or 0))
    return _rounded([out], *COST_FIELDS, digits=8)[0]


def merge_sync(payloads: list[tuple[str, dict]]) -> dict:
    """Runtimes' sync payloads (``{date: day}`` with ``__session_dates__`` and ``__parse_errors__``)
    added up per day, in the shape one runtime answers; errors named by their runtime."""
    days: dict[str, dict] = {}
    sessions: dict[str, int] = {}
    errors: list[str] = []
    for name, payload in payloads:
        payload = dict(payload or {})
        for date, count in (payload.pop("__session_dates__", None) or {}).items():
            sessions[date] = sessions.get(date, 0) + count
        errors.extend(f"{name}: {error}" for error in payload.pop("__parse_errors__", None) or [])
        for date, day in payload.items():
            if str(date).startswith("__") or not isinstance(day, dict):
                continue
            days[date] = _sum_day(days[date], day) if date in days else copy.deepcopy(day)
    out: dict = dict(sorted(days.items()))
    out["__session_dates__"] = sessions
    if errors:
        out["__parse_errors__"] = errors
    return out


def _add_daily(rows_a: list, rows_b: list, keys: tuple) -> list:
    out = {r["date"]: dict(r) for r in rows_a}
    has_breakdown = any("tokenBreakdown" in row for row in rows_a)
    for r in rows_b:
        o = out.setdefault(r["date"], {"date": r["date"], **{k: 0 for k in keys}})
        if "tokenBreakdown" in o or "tokenBreakdown" in r:
            o["tokenBreakdown"] = _breakdown(o, r, "tokens")
        elif has_breakdown:
            o["tokenBreakdown"] = None if r.get("tokens", 0) else dict.fromkeys(("input", "output", "cacheRead", "cacheWrite"), 0)
        for k in keys:
            o[k] = o.get(k, 0) + r.get(k, 0)
    for o in out.values():
        if isinstance(o.get("cost"), float):
            o["cost"] = round(o["cost"], 6)
    return [out[d] for d in sorted(out)]


def _breakdown(a: dict, b: dict, tokens: str = "totalTokens"):
    """Native totals stay exact even when their four components are unavailable."""
    if any(p.get(tokens, 0) and p.get("tokenBreakdown") is None for p in (a, b)):
        return None
    return _add(a.get("tokenBreakdown") or {}, b.get("tokenBreakdown") or {})


def add_card(a: dict, b: dict) -> dict:
    """A runtime's own summary card added to the rest's."""
    return {**a, "totalCost": round(a["totalCost"] + b["totalCost"], 6),
            "totalMessages": a["totalMessages"] + b["totalMessages"], "totalTokens": a["totalTokens"] + b["totalTokens"],
            **({"tokenBreakdown": _breakdown(a, b)} if "tokenBreakdown" in a or "tokenBreakdown" in b else {}),
            "dailyCost": _add_daily(a["dailyCost"], b["dailyCost"], ("cost", "tokens", "messages"))}


def add_analytics(a: dict, b: dict) -> dict:
    """A runtime's own analytics added to the rest's. Response times stay the rest's when it
    has none (its rows are 0)."""
    if any(v for v in b["stats"].values() if _number(v)) and not any(v for v in a["stats"].values() if _number(v)):
        out = copy.deepcopy(b)
        if "tokenBreakdown" in a["stats"]:
            out["stats"]["tokenBreakdown"] = _breakdown(a["stats"], b["stats"])
            out["runtimeUsage"] = a.get("runtimeUsage", [])
            for row in out["costAndTokens"]:
                row["tokenBreakdown"] = None if row["tokens"] else dict.fromkeys(a["stats"]["tokenBreakdown"] or {}, 0)
        return out
    stats = dict(a["stats"])
    stats["totalCost"] = round(stats["totalCost"] + b["stats"]["totalCost"], 6)
    stats["totalTokens"] += b["stats"]["totalTokens"]
    stats["totalMessages"] += b["stats"]["totalMessages"]
    if "tokenBreakdown" in a["stats"] or "tokenBreakdown" in b["stats"]:
        stats["tokenBreakdown"] = _breakdown(a["stats"], b["stats"])
    if not stats["avgLatencyMs"]:
        stats["avgLatencyMs"] = b["stats"]["avgLatencyMs"]
    performance = {r["date"]: r for r in b["performance"]}
    for row in a["performance"]:
        if row["avgMs"] or row["date"] not in performance:
            performance[row["date"]] = row
    tools = {t["name"]: dict(t) for t in a["toolUsage"]["tools"]}
    for t in b["toolUsage"]["tools"]:
        tools.setdefault(t["name"], {**t, "count": 0})["count"] += t["count"]
    models = {(m["model"], m["provider"]): dict(m) for m in a["modelUsage"]}
    for m in b["modelUsage"]:
        o = models.setdefault((m["model"], m["provider"]), {**m, "calls": 0, "tokens": 0, "cost": 0.0})
        o["calls"] += m["calls"]
        o["tokens"] += m["tokens"]
        o["cost"] = round(o["cost"] + m["cost"], 6)
    return {**a, "stats": stats, "performance": _by_date(list(performance.values())),
            "costAndTokens": _add_daily(a["costAndTokens"], b["costAndTokens"], ("tokens", "cost")),
            "messages": _add_daily(a["messages"], b["messages"], ("total", "user", "assistant", "toolCalls")),
            "toolUsage": {"totalCalls": a["toolUsage"]["totalCalls"] + b["toolUsage"]["totalCalls"],
                          "uniqueTools": len(tools), "tools": sorted(tools.values(), key=lambda t: -t["count"])},
            "modelUsage": sorted(models.values(), key=lambda m: -m["cost"])}


def add_sessions(a: dict, b: dict) -> dict:
    sessions = a["sessions"] + b["sessions"]
    return {**a, "count": len(sessions), "sessions": sessions}


_SUMMARY_ROWS = {"dailyBreakdown": ("date",), "dailyMessageCounts": ("date",),
                 "dailyModelUsage": ("date", "provider", "model"),
                 "modelUsage": ("provider", "model")}


def add_summary(a: dict, b: dict) -> dict:
    """A runtime's own summary added to the rest's: totals summed, its sessions listed after
    theirs, day and model rows merged. Latency stays the rest's when it has none."""
    if "error" in b:
        return a
    if "error" in a:
        return b
    out = {k: (_add(v, b[k]) if k in b and _number(v) else v) for k, v in a.items()}
    for k in ("totalCost", "inputCost", "outputCost", "cacheReadCost", "cacheWriteCost"):
        if isinstance(out.get(k), float):
            out[k] = round(out[k], 6)
    out["messageCounts"] = _add(a.get("messageCounts") or {}, b.get("messageCounts") or {})
    for k, key in _SUMMARY_ROWS.items():
        out[k] = _merge_rows([a.get(k), b.get(k)], key)
        if key[0] == "date":
            out[k] = _by_date(out[k])
    out["dailyLatency"] = _by_date(list({r["date"]: r for r in (b.get("dailyLatency") or []) + (a.get("dailyLatency") or [])}.values()))
    out["activityDates"] = sorted(set(a.get("activityDates") or []) | set(b.get("activityDates") or []))
    firsts = [x for x in (a.get("firstActivity"), b.get("firstActivity")) if x]
    lasts = [x for x in (a.get("lastActivity"), b.get("lastActivity")) if x]
    out["firstActivity"], out["lastActivity"] = (min(firsts) if firsts else None), (max(lasts) if lasts else None)
    out["durationMs"] = (out["lastActivity"] - out["firstActivity"]) if firsts and lasts else None
    tools = _merge_rows([(a.get("toolUsage") or {}).get("tools"), (b.get("toolUsage") or {}).get("tools")], ("name",))
    out["toolUsage"] = {"totalCalls": sum(t["count"] for t in tools), "uniqueTools": len(tools),
                        "tools": sorted(tools, key=lambda t: -t["count"])}
    out["sessions"] = (a.get("sessions") or []) + (b.get("sessions") or [])
    out["sessionCount"] = len(out["sessions"])
    if not (a.get("latency") or {}).get("count"):
        out["latency"] = b.get("latency") or a.get("latency")
    return out


def _window_dates(window: Optional[dict]) -> Callable[[str], bool]:
    """Whether a ``YYYY-MM-DD`` day is in the window (in its zone)."""
    start_ms, end_ms, _ = uc.window_to_ms(window or {})
    if start_ms is None and end_ms is None:
        return lambda _day: True
    zone = uc.window_zone(window) if window and "days" in window else uc.resolve_tz("utc")
    day = lambda ms: datetime.fromtimestamp(ms / 1000, zone).strftime("%Y-%m-%d")
    first, last = (day(start_ms) if start_ms else ""), (day(end_ms) if end_ms else "9999")
    return lambda d: first <= d <= last


def _own_card(found: list[dict], window: dict) -> dict:
    """A summary card from sessions' own summaries (per-day rows in the window)."""
    keep = _window_dates(window)
    days: dict[str, dict] = {}
    for g in found:
        assistant = {r["date"]: r.get("assistant", 0) for r in g.get("dailyMessageCounts") or []}
        for r in g.get("dailyBreakdown") or []:
            if keep(r["date"]):
                o = days.setdefault(r["date"], {"date": r["date"], "cost": 0.0, "tokens": 0, "messages": 0})
                o["cost"] += r.get("cost") or 0.0
                o["tokens"] += r.get("tokens") or 0
                o["messages"] += assistant.get(r["date"], 0)
    rows = [{**d, "cost": round(d["cost"], 6)} for _k, d in sorted(days.items())]
    return {"days": int(window.get("days", 5)) if "days" in window else 5,
            "totalCost": round(sum(r["cost"] for r in rows), 6), "totalMessages": sum(r["messages"] for r in rows),
            "totalTokens": sum(r["tokens"] for r in rows), "dailyCost": rows}


def _own_analytics(found: list[dict], window: dict) -> dict:
    """Analytics from sessions' own summaries (per-day rows in the window)."""
    keep = _window_dates(window)
    merged = _merge_summaries(found)
    cost_tokens = [r for r in merged.get("dailyBreakdown") or [] if keep(r["date"])]
    messages = [{k: r.get(k, 0) for k in ("date", "total", "user", "assistant", "toolCalls")}
                for r in merged.get("dailyMessageCounts") or [] if keep(r["date"])]
    performance = [{k: r.get(k, 0) for k in ("date", "avgMs", "p95Ms", "minMs", "maxMs")}
                   for r in merged.get("dailyLatency") or [] if keep(r["date"])]
    models = [{"model": m["model"], "provider": m["provider"], "calls": m.get("count", 0),
               "tokens": (m.get("totals") or {}).get("totalTokens", 0), "cost": (m.get("totals") or {}).get("totalCost", 0.0)}
              for m in merged.get("modelUsage") or []]
    return {"stats": {"totalCost": round(sum(r.get("cost") or 0.0 for r in cost_tokens), 6),
                      "totalTokens": sum(r.get("tokens") or 0 for r in cost_tokens),
                      "totalMessages": sum(r["total"] for r in messages), "avgLatencyMs": 0},
            "costAndTokens": [{"date": r["date"], "tokens": r.get("tokens") or 0, "cost": r.get("cost") or 0.0}
                              for r in cost_tokens],
            "messages": messages, "performance": performance,
            "toolUsage": merged.get("toolUsage") or {"totalCalls": 0, "uniqueTools": 0, "tools": []},
            "modelUsage": models}


def _own_dashboard(found: list[dict], window: dict) -> dict:
    """A dashboard from sessions' own summaries (per-day rows in the window)."""
    keep = _window_dates(window)
    merged = _merge_summaries(found)
    messages = {r["date"]: r.get("total", 0) for r in merged.get("dailyMessageCounts") or []}
    daily = [{"date": r["date"], "cost": round(r.get("cost") or 0.0, 6), "tokens": r.get("tokens") or 0,
              "messages": messages.get(r["date"], 0)} for r in merged.get("dailyBreakdown") or [] if keep(r["date"])]
    tokens = {"input": merged.get("input", 0), "output": merged.get("output", 0), "reasoning": 0,
              "cache_read": merged.get("cacheRead", 0), "cache_write": merged.get("cacheWrite", 0)}
    by_model = [{"model_id": m["model"], "provider_id": m["provider"], "message_count": m.get("count", 0),
                 "total_cost": round((m.get("totals") or {}).get("totalCost", 0.0), 6),
                 "total_tokens": {"input": (m.get("totals") or {}).get("input", 0),
                                  "output": (m.get("totals") or {}).get("output", 0), "reasoning": 0,
                                  "cache_read": (m.get("totals") or {}).get("cacheRead", 0),
                                  "cache_write": (m.get("totals") or {}).get("cacheWrite", 0)}}
                for m in merged.get("modelUsage") or []]
    by_session = sorted(({"session_id": g.get("sessionId"), "title": g.get("title") or "Untitled Session",
                          "total_cost": round(g.get("totalCost") or 0.0, 6),
                          "total_tokens": (g.get("input") or 0) + (g.get("output") or 0),
                          "message_count": (g.get("messageCounts") or {}).get("total", 0), "time_created": ""}
                         for g in found), key=lambda r: -r["total_tokens"])
    none = {"avg": 0, "median": 0, "p95": 0, "min": 0, "max": 0, "count": 0}
    return {"total_cost": round(sum(r["cost"] for r in daily), 6), "total_tokens": tokens,
            "total_sessions": len(found), "total_messages": sum(r["messages"] for r in daily),
            "avg_tokens_per_session": round((tokens["input"] + tokens["output"]) / len(found), 2) if found else 0,
            "avg_response_time": 0, "by_model": by_model, "by_session": by_session[:10], "daily": daily,
            "response_time": none}


def _merge_summaries(found: list[dict]) -> dict:
    out: Optional[dict] = None
    for g in found:
        one = {**g, "sessions": [g]}
        out = one if out is None else add_summary(out, one)
    return out or {}


class Usage:
    """Every runtime's usage views as one. ``keep``, a set of ``(runtime, session id)``,
    narrows them to some sessions (a project's): a runtime that answers its own views
    adds each kept session's own summary (its ``get_session``) instead."""

    def __init__(self, store: Store, runtimes: list[Runtime], keep: Optional[set] = None, *, narrow: bool = False) -> None:
        first = _space_agent_name()
        ordered = sorted(runtimes, key=lambda r: (r.name != first, r.name))
        self.store, self.keep, self.narrow = store, keep, narrow
        self.served = [r for r in ordered if r.served]
        self.own = [] if keep is not None else [r for r in ordered if not r.served]
        self.own_kept: list[tuple[Runtime, list[str]]] = [] if keep is None else [
            (r, sorted(n for rt, n in keep if rt == r.name)) for r in ordered if not r.served
            and any(rt == r.name for rt, _n in keep)]

    @property
    def totals(self) -> Totals:
        return Totals(self.store, self.served, self.keep, narrow=self.narrow)

    def recorded_sessions(self) -> set[tuple[str, str]]:
        """Session identities only; checking index coverage must not aggregate usage."""
        found = self.totals.identities()
        for runtime, _ in self.own_kept:
            found.update((runtime.name, row["sessionId"])
                         for row in self._kept_sessions(None, only=runtime.name))
        return found

    def _own(self, view: str, *args: Any, named: bool = False, **kwargs: Any) -> list:
        """The answers of runtimes that answer ``view`` themselves; a failing one is left out."""
        out, first_error = [], None
        for r in self.own:
            fn: Optional[Callable] = getattr(r.module, view, None)
            if not callable(fn):
                continue
            try:
                answer = fn(*args, **kwargs)
                out.append((r.name, answer) if named else answer)
            except Exception as exc:  # noqa: BLE001 - one failing runtime must not blank the others
                logger.warning("usage: %s.%s failed, leaving it out: %s", r.name, view, exc)
                first_error = first_error or exc
        if first_error is not None and not out and not self.served:
            raise first_error
        return out

    def _kept_sessions(self, window: Optional[dict], only: Optional[str] = None) -> list[dict]:
        """Each kept session's own summary, from the runtimes that answer their own views."""
        out = []
        for r, natives in self.own_kept:
            if only is not None and r.name != only:
                continue
            fn = getattr(r.module, "get_session", None)
            for native in natives if callable(fn) else ():
                try:
                    found = fn(native, window=window)
                except Exception as exc:  # noqa: BLE001 - one failing session must not blank the rest
                    logger.warning("usage: %s.get_session failed, leaving it out: %s", r.name, exc)
                    continue
                if isinstance(found, dict) and "error" not in found:
                    out.append(found)
        return out

    def dashboard(self, *, window: dict) -> dict:
        answers = []
        if self.served:
            answers.append((None, self.totals.dashboard(window=window, label=True)))
        answers += self._own("dashboard", window=window, named=True)
        for r, _natives in self.own_kept:
            found = [g for g in self._kept_sessions(None, only=r.name)]
            if found:
                answers.append((r.name, _own_dashboard(found, window)))
        if not answers:
            raise AttributeError("no runtime answers dashboard()")
        return merge_dashboards(answers)

    def summary_card(self, *, window: dict, breakdown: bool = True) -> dict:
        out = self.totals.summary_card(window=window, breakdown=breakdown)
        for other in self._own("summary_card", window=window):
            out = add_card(out, other)
        found = self._kept_sessions(None)
        return add_card(out, _own_card(found, window)) if found else out

    def analytics(self, *, window: dict, breakdown: bool = True) -> dict:
        out = self.totals.analytics(window=window, breakdown=breakdown)
        for other in self._own("analytics", window=window):
            out = add_analytics(out, other)
        found = self._kept_sessions(None)
        return add_analytics(out, _own_analytics(found, window)) if found else out

    def summary(self, *, window: dict, detail: bool = True) -> dict:
        out = self.totals.summary(window=window, detail=detail)
        for other in self._own("summary", window=window):
            out = add_summary(out, other)
        found = self._kept_sessions(window)
        return add_summary(out, _merge_summaries(found)) if found else out

    def list_sessions(self) -> dict:
        out = self.totals.list_sessions()
        for other in self._own("list_sessions"):
            out = add_sessions(out, other)
        rows = [{"sessionId": g.get("sessionId"), "sessionFile": g.get("sessionFile"),
                 "messageCount": (g.get("messageCounts") or {}).get("assistant", 0),
                 "totalTokens": g.get("totalTokens", 0), "totalCost": g.get("totalCost", 0.0),
                 "firstActivity": g.get("firstActivity"), "lastActivity": g.get("lastActivity")}
                for g in self._kept_sessions(None)]
        return add_sessions(out, {"sessions": rows}) if rows else out

    def get_session(self, session_id: str, *, window: Optional[dict] = None) -> Optional[dict]:
        found = Totals(self.store, self.served, self.keep, only=session_id).get_session(session_id, window=window)
        if found is not None:
            return found
        kept = [r for r, natives in self.own_kept if session_id in natives]
        for r in self.own or kept:
            fn = getattr(r.module, "get_session", None)
            if callable(fn):
                try:
                    found = fn(session_id, window=window)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("usage: %s.get_session failed, leaving it out: %s", r.name, exc)
                    continue
                if found is not None:
                    return found
        return None

    def sync_payload(self, *, since_date: Optional[str] = None) -> dict:
        """Every runtime's days added up. Any runtime that fails, or whose usage module doesn't
        load, fails the whole answer: a day sent without its share would go out short."""
        if _broken:
            name, reason = sorted(_broken.items())[0]
            raise ImportError(f"{name}'s usage module doesn't load ({reason})")
        own = [(r.name, getattr(r.module, "sync_payload", None) or r.module.aggregate_for_sync) for r in self.own]
        stored = [("usage service", self.totals.aggregate_for_sync(since_date=since_date))] if self.served else []
        return merge_sync(stored + [(name, fn(since_date=since_date)) for name, fn in own])
