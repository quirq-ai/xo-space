"""The Sessions view's share of one runtime the service reads, from the day totals.

The same view for every runtime: a row per session (its sub-agents in it and listed
under it), per-day totals by model, by session and by tool. A session starts at its
first activity (a sent message or a model call); its turns are its model calls; one
whose messages have no recorded call is listed with its usage unknown, never zero. Its shape is the one
``visualizer/session_telemetry`` merges across runtimes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .runtimes import Runtime
from .store import Store
from .query import session_history

MAX_SESSIONS = 500       # rows listed (the totals count every session)
MAX_TOOLS = 10           # tools listed per session


def _iso(us: int) -> str:
    t = datetime.fromtimestamp(us / 1_000_000, timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def _project_name(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1] if path else "(unknown)"


class _Totals:
    __slots__ = ("fresh", "output", "cache_read", "cache_write", "cost", "priced", "calls", "first", "last", "models")

    def __init__(self) -> None:
        self.fresh = self.output = self.cache_read = self.cache_write = self.calls = self.priced = 0
        self.cost = 0.0
        self.first = self.last = None
        self.models: dict[str, list] = {}

    def add(self, other: "_Totals") -> None:
        for k in ("fresh", "output", "cache_read", "cache_write", "cost", "priced", "calls"):
            setattr(self, k, getattr(self, k) + getattr(other, k))

    @property
    def tokens(self) -> int:
        return self.fresh + self.output + self.cache_read + self.cache_write


def contribution(store: Store, rt: Runtime) -> dict:
    """The runtime's sessions, totals and day rows, as one Sessions view provider."""
    known_cost = rt.cost != "unavailable"
    sessions, sent, daily, tool_rows = session_history(store, rt)
    owner_of = {s: native.split("/", 1)[0] for s, native, *_ in sessions}

    totals: dict[int, _Totals] = {}
    by_day_model: dict[tuple, list] = {}
    by_day_session: dict[tuple, list] = {}
    for s, day, model, calls, fresh, output, cr, cw, cost, priced, first, last in daily:
        t = totals.get(s) or totals.setdefault(s, _Totals())
        t.fresh += fresh
        t.output += output
        t.cache_read += cr
        t.cache_write += cw
        t.cost += cost
        t.priced += priced
        t.calls += calls
        t.first = first if t.first is None else min(t.first, first)
        t.last = last if t.last is None else max(t.last, last)
        m = t.models.setdefault(model, [0, first])
        m[0] += fresh + output
        m[1] = min(m[1], first)
        tokens = fresh + output + cr + cw
        for key, into in (((day, model), by_day_model), ((day, owner_of[s]), by_day_session)):
            x = into.setdefault(key, [0, 0.0, 0, 0])
            x[0] += tokens
            x[1] += cost
            x[2] += priced
            x[3] += calls

    tools: dict[int, dict] = {}
    by_day_tool: dict[tuple, list] = {}
    for s, day, name, calls, errors in tool_rows:
        x = tools.setdefault(s, {}).setdefault(name, [0, 0])
        x[0] += calls
        x[1] += errors
        x = by_day_tool.setdefault((day, name), [0, 0])
        x[0] += calls
        x[1] += errors

    def cost_of(cost: float, priced: int, calls: int) -> tuple[Optional[float], bool]:
        known = known_cost and priced == calls
        return (cost if known_cost and (priced or not calls) else None), known   # nothing priced: unknown, not $0

    rows, children = [], {}
    for s, native, parent, project, version in sessions:
        t, (first, last) = totals.get(s), sent.get(s, (None, None))
        if t is None and (parent or first is None):
            continue            # a sub-agent with no call, or a session with no activity
        spans = [x for x in (first, t and t.first) if x is not None], [x for x in (last, t and t.last) if x is not None]
        item = {"s": s, "native": native, "project": project, "version": version,
                "start": min(spans[0]), "end": max(spans[1]), "t": t or _Totals()}
        (children.setdefault(native.split("/", 1)[0], []) if parent else rows).append(item)
    rows.sort(key=lambda r: r["start"], reverse=True)
    kept = {r["native"] for r in rows[:MAX_SESSIONS]}

    out, all_tokens, all_cost, all_priced, all_calls, unknown = [], 0, 0.0, 0, 0, 0
    for i, r in enumerate(rows):
        kids = children.get(r["native"], [])
        own: _Totals = r["t"]
        whole = _Totals()
        whole.add(own)
        for k in kids:
            whole.add(k["t"])
        all_tokens += whole.tokens
        all_cost += whole.cost
        all_priced += whole.priced
        all_calls += whole.calls
        known = whole.calls > 0     # prompts sent but no call recorded: its usage is unknown, never zero
        unknown += not known
        if i >= MAX_SESSIONS:
            continue
        cost, cost_known = cost_of(whole.cost, whole.priced, whole.calls) if known else (None, False)
        models = own.models or {m: v for k in kids for m, v in k["t"].models.items()}
        model = min(models.items(), key=lambda kv: (-kv[1][0], kv[1][1]))[0] if models else ""
        start, end = r["start"], max([r["end"]] + [k["end"] for k in kids])
        tokens = whole.tokens if known else None
        own_tools = tools.get(r["s"], {})
        out.append({
            "id": r["native"], "key": f"{rt.name}:{r['native']}", "agent": rt.name,
            "project": _project_name(r["project"]), "project_path": r["project"],
            "started_at": _iso(start), "ended_at": _iso(end),
            "duration_sec": max(0, (end - start) // 1_000_000), "model": model,
            "agent_version": r["version"] or "", "turns": whole.calls,
            **{k: (getattr(whole, k) if known else None) for k in ("fresh", "output", "cache_read", "cache_write")},
            "tokens": tokens, "own_tokens": own.tokens if known else None, "total_tokens": tokens,
            "tokens_known": known, "unclassified": 0, "breakdown_known": known,
            "cost": cost, "cost_known": cost_known,
            "tools": [{"name": name or "?", "calls": c, "errors": e} for name, (c, e) in
                      sorted(sorted(own_tools.items()), key=lambda kv: -kv[1][0])][:MAX_TOOLS],
            "subagents": [{"id": k["native"], "tokens": k["t"].tokens, "own_tokens": k["t"].tokens,
                           "total_tokens": k["t"].tokens, "turns": k["t"].calls,
                           **dict(zip(("cost", "cost_known"), cost_of(k["t"].cost, k["t"].priced, k["t"].calls)))}
                          for k in kids],
        })

    projects = sorted({_project_name(r["project"]) for r in rows})
    total_cost, cost_complete = cost_of(all_cost, all_priced, all_calls)
    cost_complete = cost_complete and known_cost and not unknown

    def day_rows(items: dict, key: str, extra=lambda k: {}) -> list:
        return [{"day": day, "agent": rt.name, key: k, "tokens": v[0],
                 **dict(zip(("cost", "cost_known"), cost_of(v[1], v[2], v[3]))), **extra(k)}
                for (day, k), v in sorted(items.items())]

    return {
        "source": {"id": rt.name, "label": rt.label, "cost_status": rt.cost},
        "meta_priority": rt.order,
        "meta": {"pricing_version": rt.pricing},
        "totals": {"sessions": len(rows), "tokens": all_tokens, "cost_usd": total_cost, "projects": len(projects),
                   "cost_complete": cost_complete, "tokens_complete": not unknown,
                   "sessions_by_agent": {rt.name: len(rows)} if rows else {}},
        "project_keys": projects,
        "daily_models": day_rows(by_day_model, "model"),
        "daily_sessions": [r for r in day_rows(by_day_session, "session_id",
                                               lambda k: {"session_key": f"{rt.name}:{k}"})
                           if r["session_id"] in kept],
        "sessions": out,
        "daily_tools": [{"day": d, "agent": rt.name, "name": n or "?", "calls": v[0], "errors": v[1]}
                        for (d, n), v in sorted(by_day_tool.items())],
    }
