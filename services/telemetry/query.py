"""Every usage view of the stored runtimes, read from the totals ``Store.derive`` keeps.

The database adds up; a view only arranges the rows. Nothing here opens a call.
"""
from __future__ import annotations

import copy
import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Optional

from services.cowork_agent.adapters import usage_common as uc

from .runtimes import Runtime
from .store import Store, zone_of

_RESPONSE_LIMIT_US = 600_000_000    # a reply more than ten minutes after the message isn't timed
_DAY_MS = 86_400_000
_SPLIT = ("input", "output", "cache_read", "cache_write")
_USAGE = ("day,model,provider,sum(prompts),sum(calls),sum(fresh),sum(output),sum(cache_read),sum(cache_write),"
          "coalesce(sum(cost),0.0),sum(priced),sum(errors),min(first_us),max(last_us)")


@lru_cache(4096)
def _day(n: int) -> str:
    return date.fromordinal(719163 + n).isoformat()


def _iso_ms(us: int) -> str:
    t = datetime.fromtimestamp(us / 1_000_000, timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def session_history(store: Store, rt: Runtime):
    db = store.reader()
    db.execute("begin")
    try:
        sessions = db.execute("select id,native,parent,project,version from sessions where runtime=?",
                              (rt.name,)).fetchall()
        # each session's own messages (a copy counts where it was sent): with its calls, its span
        sent = {s: (first, last) for s, first, last in db.execute(
            "select d.session,min(d.first_us),max(d.last_us) from day_usage d join sessions s on s.id=d.session"
            " where s.runtime=? and zone=0 and d.prompts>0 group by d.session", (rt.name,))}
        daily = db.execute("select d.session,date(d.day*86400,'unixepoch'),d.model,d.calls,d.fresh,d.output,d.cache_read,"
                           "d.cache_write,coalesce(d.cost,0),d.priced,d.first_us,d.last_us from day_usage d join sessions s"
                           " on s.id=d.session where s.runtime=? and d.zone=0 and d.calls>0 order by 1,2", (rt.name,)).fetchall()
        tool_rows = db.execute("select t.session,date(t.observed_day*86400,'unixepoch'),t.name,t.calls,t.errors from day_tools t"
                               " join sessions s on s.id=t.session where s.runtime=? and t.zone=0", (rt.name,)).fetchall()
    finally:
        db.execute("commit")
    return sessions, sent, daily, tool_rows


class Window:
    """A window's days, as the totals number them."""

    def __init__(self, window: Optional[dict]) -> None:
        self.start, self.end, self.days = uc.window_to_ms(window)
        self.zone = uc.window_zone(window)
        self.offset = zone_of(datetime.now(self.zone))
        shift = self.offset * 900_000
        self.first = (self.start + shift) // _DAY_MS if self.start else -1
        self.last = (self.end + shift) // _DAY_MS if self.end else 1 << 40

    def axis(self, days: int) -> list[str]:
        today = datetime.now(self.zone).date()
        return [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]


class Totals:
    """Some sessions' totals. ``keep``: only these ``(runtime, id)`` (a sub-agent's, its parent's)."""

    @property
    def db(self) -> sqlite3.Connection:
        return self.store.reader()  # this thread's connection: a dependency and its endpoint run on different threads

    def __init__(self, store: Store, served: list[Runtime], keep: Optional[set] = None, only: Optional[str] = None,
                 *, narrow: bool = False) -> None:
        self.store, self.served, self.keep = store, served, keep
        names = {r.name for r in served}
        # Without identities there is no scope to narrow; an empty keep is a real empty scope.
        self.narrow = only is not None or (narrow and keep is not None)
        pick, args = "", ()
        if self.narrow:
            keys = ([k for k in keep if only is None or k[1] == only] if keep is not None
                    else [(name, only) for name in names])
            own = "from json_each(?) j cross join sessions k on k.runtime=j.value->>0 and k.native=j.value->>1"
            pick = f" and s.id in (select k.id {own} union select c.id {own} cross join sessions c on c.parent=k.id)"
            args = (json.dumps(sorted(keys)),) * 2
        rows = self.db.execute("select s.id,s.runtime,coalesce(p.native,s.native),s.name,s.native from sessions s"
                               f" left join sessions p on p.id=s.parent where s.last_us is not null{pick} order by s.id", args).fetchall()
        self.rows = [r for r in rows if r[1] in names and (only is None or r[2] == only)
                     and (keep is None or (r[1], r[2]) in keep)]
        self.runtime = {r[0]: r[1] for r in self.rows}
        self.most = not self.narrow and len(self.rows) * 2 > len(rows)
        self._priced = {r.name for r in served if r.cost != "unavailable"}
        self.root = {r[0]: r[2] for r in self.rows}
        self.where, self.args = ("", ()) if not self.narrow and len(self.rows) == len(rows) else (
            " and session in (select value from json_each(?))", (json.dumps(list(self.root)),))

    def usage(self, w: Window, columns: str, group: str) -> list[tuple]:
        if not self.rows:
            return []
        index = " indexed by day_usage_session" if self.narrow else ""
        order = "order by day,session,model,provider" if self.narrow and not group else group
        return self.db.execute(f"select {columns} from day_usage{index} where zone=? and day between ? and ?{self.where} {order}",
                               (w.offset, w.first, w.last, *self.args)).fetchall()

    def tools(self, w: Window, columns: str, group: str) -> list[tuple]:
        if not self.rows:
            return []
        index = " indexed by day_tools_session" if self.narrow else ""
        order = "order by day,observed_day,session,name" if self.narrow and not group else group
        return self.db.execute(f"select {columns} from day_tools{index} where linked=1 and zone=? and day between ? and ?"
                               f"{self.where} {order}", (w.offset, w.first, w.last, *self.args)).fetchall()

    def replies(self, w: Window, columns: str, only: str = "") -> list[tuple]:
        """The replies in the window to messages in it."""
        if not self.rows:
            return []
        since = (w.start or 0) * 1000
        return self.db.execute(f"select {columns} from replies where at between ? and ? and asked>=?{only}{self.where}",
                               (since, w.end * 1000 + 999 if w.end else 1 << 62, since, *self.args)).fetchall()

    def delays(self, w: Window) -> list[tuple]:
        """``(session, day, ms)`` of every reply that took time."""
        return self.replies(w, f"session,(at+{w.offset * 900_000_000})/{_DAY_MS * 1000},at/1000-asked/1000",
                            " and at/1000>asked/1000")

    def names(self) -> dict[str, str]:
        """Each session's file, its first row's, in order."""
        out: dict[str, str] = {}
        for _id, _runtime, root, name, native in self.rows:
            out.setdefault(root, name or native.rsplit("/", 1)[-1])
        return out

    def identities(self) -> set[tuple[str, str]]:
        return {(r[1], r[2]) for r in self.rows}

    def breakdowns(self, w: Window) -> tuple[dict, dict, list]:
        keys = ("input", "output", "cacheRead", "cacheWrite")
        total, days, runtimes = dict.fromkeys(keys, 0), {}, {}
        for sid, day, *values in self.usage(
                w, "session,day,sum(fresh),sum(output),sum(cache_read),sum(cache_write)", "group by 1,2"):
            dated = days.setdefault(_day(day), dict.fromkeys(keys, 0))
            runtime = runtimes.setdefault(self.runtime[sid], dict.fromkeys(keys, 0))
            for key, value in zip(keys, values):
                total[key] += value
                dated[key] += value
                runtime[key] += value
        return total, days, [{"runtime": name, "totalTokens": sum(tokens.values()), "tokenBreakdown": tokens}
                             for name, tokens in sorted(runtimes.items())]

    # ── views ───────────────────────────────────────────────────────────────
    def summary_card(self, *, window: dict, breakdown: bool = True) -> dict:
        w, days = Window(window), int(window.get("days", 5))
        rows = {_day(d): (c, t, n) for d, c, t, n in self.usage(
            w, "day,coalesce(sum(cost),0.0),sum(fresh+output+cache_read+cache_write),sum(calls)", "group by 1")}
        none = (0.0, 0, 0)
        daily = [(d, *rows.get(d, none)) for d in w.axis(days)] if rows else []
        tokens, dated, runtimes = self.breakdowns(w) if breakdown else ({}, {}, [])
        return {"days": days, "totalCost": round(sum(r[0] for r in rows.values()), 6),
                "totalMessages": sum(r[2] for r in rows.values()), "totalTokens": sum(r[1] for r in rows.values()),
                **({"tokenBreakdown": tokens, "runtimeUsage": runtimes} if breakdown else {}),
                "dailyCost": [{"date": d, "cost": round(c, 6), "tokens": t, "messages": n,
                               **({"tokenBreakdown": dated.get(d, dict.fromkeys(tokens, 0))} if breakdown else {})} for d, c, t, n in daily]}

    def analytics(self, *, window: dict, breakdown: bool = True) -> dict:
        w = Window(window)
        usage = self.usage(w, _USAGE, "group by 1,2,3")
        days: dict[str, list] = defaultdict(lambda: [0, 0.0, 0, 0, 0])       # tokens, cost, user, assistant, tools
        models: dict[tuple, list] = {}
        for d, model, provider, users, calls, fresh, output, cr, cw, cost, *_ in usage:
            tokens = fresh + output + cr + cw
            day = days[_day(d)]
            for i, v in enumerate((tokens, cost, users, calls)):
                day[i] += v
            if calls:
                m = models.setdefault((model, provider), [0, 0, 0.0])
                for i, v in enumerate((calls, tokens, cost)):
                    m[i] += v
        if not usage:
            return {"stats": {"totalCost": 0, "totalTokens": 0, "totalMessages": 0, "avgLatencyMs": 0,
                              **({"tokenBreakdown": dict.fromkeys(("input", "output", "cacheRead", "cacheWrite"), 0)} if breakdown else {})},
                    **({"runtimeUsage": []} if breakdown else {}),
                    "costAndTokens": [], "messages": [], "performance": [],
                    "toolUsage": {"totalCalls": 0, "uniqueTools": 0, "tools": []}, "modelUsage": []}
        for d, n in self.tools(w, "day,sum(calls)", "group by 1"):
            days[_day(d)][4] = n
        delays: dict[str, list] = defaultdict(list)
        for _s, d, ms in self.delays(w):
            delays[_day(d)].append(ms)
        every = [ms for v in delays.values() for ms in v]
        none, axis = [0, 0.0, 0, 0, 0], w.axis(w.days or 5)
        performance = []
        for d in axis:
            if not delays.get(d):
                continue
            stats = uc._latency_stats(delays.get(d, []))
            performance.append({"date": d, **{k: stats[k] for k in ("avgMs", "p95Ms", "minMs", "maxMs")}})
        rows = [(d, days.get(d, none)) for d in axis]
        tokens, dated, runtimes = self.breakdowns(w) if breakdown else ({}, {}, [])
        return {
            "stats": {"totalCost": round(sum(v[1] for v in days.values()), 6), "totalTokens": sum(v[0] for v in days.values()),
                      "totalMessages": sum(v[2] + v[3] for v in days.values()),
                      "avgLatencyMs": round(sum(every) / len(every)) if every else 0,
                      **({"tokenBreakdown": tokens} if breakdown else {})},
            **({"runtimeUsage": runtimes} if breakdown else {}),
            "costAndTokens": [{"date": d, "tokens": v[0], "cost": round(v[1], 6),
                               **({"tokenBreakdown": dated.get(d, dict.fromkeys(tokens, 0))} if breakdown else {})} for d, v in rows],
            "messages": [{"date": d, "total": v[2] + v[3], "user": v[2], "assistant": v[3], "toolCalls": v[4]} for d, v in rows],
            "performance": performance,
            "toolUsage": _tool_usage(self.tools(w, "name,sum(calls)", "group by 1 order by min(first_us)")),
            "modelUsage": sorted(({"model": m, "provider": p, "calls": c, "tokens": t, "cost": round(cost, 6)}
                                  for (m, p), (c, t, cost) in models.items()), key=lambda m: -m["cost"])}

    def summary(self, *, window: dict, detail: bool = True) -> dict:
        """The totals and every session's. ``detail``: also daily message counts and overall latency."""
        if not self.rows:
            return {"error": "No session files found"}
        w = Window(window)
        found = self._shape(w, detail)
        if not found:
            return {"error": "No usage data found in the given range"}
        total = _together(found.values())
        sessions = [_finish(found[root], root, name, detail) for root, name in self.names().items() if root in found]
        out = _finish(total, "all", f"{len(self.rows)} files", detail)
        out["sessionCount"], out["sessions"] = len(sessions), sessions
        return out

    def get_session(self, session_id: str, *, window: Optional[dict] = None) -> Optional[dict]:
        one = Totals(self.store, self.served, self.keep, session_id)
        if not one.rows:
            return None
        w = Window(window)
        found = one._shape(w)
        if not found:
            return {"error": "No usage data found for this session in the given range"}
        root, name = next(iter(one.names().items()))
        return _finish(found[root], root, name)

    def _shape(self, w: Window, detail: bool = True) -> dict[str, dict]:
        """Each session's SessionCostSummary, its sub-agents in it, as the rows gather (``_finish`` ends it)."""
        root, out = self.root, {}
        every = copy.copy(self)
        if self.most:                       # leaving out the few unwanted rows here costs less than in SQL
            every.where, every.args = "", ()
        for s, d, model, provider, users, calls, fresh, output, cr, cw, cost, priced, errors, first, last in every.usage(
                w, "session,day,model,provider,prompts,calls,fresh,output,cache_read,cache_write,coalesce(cost,0.0),priced,"
                   "errors,first_us,last_us", ""):
            if s not in root:
                continue
            o = out.get(key := root[s])
            if o is None:
                o = out[key] = _empty(first, last)
            if first < o["firstActivity"]:
                o["firstActivity"] = first
            if last > o["lastActivity"]:
                o["lastActivity"] = last
            count = o["messageCounts"]
            count["user"] += users
            o["activityDates"][d] = None
            if detail:
                _messages(o, d, users, calls, 0, errors if calls else 0)
            if not calls:
                continue
            tokens, date = fresh + output + cr + cw, _day(d)
            count["assistant"] += calls
            count["errors"] += errors
            o["input"] += fresh
            o["output"] += output
            o["cacheRead"] += cr
            o["cacheWrite"] += cw
            o["totalTokens"] += tokens
            o["totalCost"] += cost
            o["missingCostEntries"] += calls - priced
            if (x := o["dailyBreakdown"].get(d)) is None:
                o["dailyBreakdown"][d] = {"date": date, "tokens": tokens, "cost": cost}
            else:
                x["tokens"] += tokens
                x["cost"] += cost
            if (x := o["dailyModelUsage"].get((d, provider, model))) is None:
                o["dailyModelUsage"][d, provider, model] = {"date": date, "provider": provider, "model": model,
                                                            "tokens": tokens, "cost": cost, "count": calls}
            else:
                x["tokens"] += tokens
                x["cost"] += cost
                x["count"] += calls
            if (x := o["modelUsage"].get((provider, model))) is None:
                o["modelUsage"][provider, model] = {"provider": provider, "model": model, "count": calls, "totals": {
                    "input": fresh, "output": output, "cacheRead": cr, "cacheWrite": cw, "totalTokens": tokens,
                    "totalCost": cost, "inputCost": 0.0, "outputCost": 0.0, "cacheReadCost": 0.0, "cacheWriteCost": 0.0,
                    "missingCostEntries": calls - priced}}
            else:
                x["count"] += calls
                t = x["totals"]
                for k, v in (("input", fresh), ("output", output), ("cacheRead", cr), ("cacheWrite", cw),
                             ("totalTokens", tokens), ("totalCost", cost), ("missingCostEntries", calls - priced)):
                    t[k] += v
        for s, d, name, n, errors in every.tools(w, "session,day,name,calls,errors", "") if detail else every.tools(
                w, "session,0,name,sum(calls),sum(errors)", "group by 1,3"):
            if s not in root:
                continue
            o = out[root[s]]
            o["messageCounts"]["toolCalls"] += n
            o["messageCounts"]["errors"] += errors
            o["toolUsage"][name] = o["toolUsage"].get(name, 0) + n
            if detail:
                o["activityDates"][d] = None
                _messages(o, d, 0, 0, n, errors)
        for s, d, ms in every.delays(w):
            if s not in root:
                continue
            days = out[root[s]]["dailyLatency"]
            if d in days:
                days[d].append(ms)
            else:
                days[d] = [ms]
        return out

    def list_sessions(self) -> dict:
        totals = {r[0]: r[1:] for r in self.usage(
            Window({}), "session,sum(calls),sum(fresh+output+cache_read+cache_write),coalesce(sum(cost),0.0),"
            "min(first_us),max(last_us)", "group by 1")}
        rows: dict[str, list] = {}
        for sid, root in self.root.items():
            row = rows.setdefault(root, [0, 0, 0.0, None, None])
            if sid in totals:
                calls, tokens, cost, first, last = totals[sid]
                row[0] += calls
                row[1] += tokens
                row[2] += cost
                row[3] = min(row[3] or first, first)
                row[4] = max(row[4] or last, last)
        return {"count": len(rows), "sessions": [
            {"sessionId": root, "sessionFile": name, "messageCount": rows[root][0], "totalTokens": rows[root][1],
             "totalCost": round(rows[root][2], 6),
             "firstActivity": rows[root][3] // 1000 if rows[root][3] else None,
             "lastActivity": rows[root][4] // 1000 if rows[root][4] else None} for root, name in self.names().items()]}

    def dashboard(self, *, window: dict, label: bool = False) -> dict:
        """UsageStats for the last days: totals, per day, per model, the ten largest sessions
        (a session's sub-agents in its row) and reply times (up to ten minutes)."""
        days = max(1, min(int(window["days"]) if "days" in window else Window(window).days or 30, 365))
        w = Window({"days": days, "tz": window.get("tz", "local")})
        total, total_cost, users, calls_n, unpriced = uc.empty_tokens(), 0.0, 0, 0, 0
        by_day, by_model = {}, {}
        for d, model, provider, prompts, calls, fresh, output, cr, cw, cost, priced, *_ in self.usage(
                w, _USAGE, "group by 1,2,3 order by min(first_us)"):
            users += prompts
            if not calls:
                continue
            calls_n += calls
            total_cost += cost
            day = by_day.setdefault(_day(d), {"cost": 0.0, "tokens": 0, "messages": 0, "total_tokens": uc.empty_tokens()})
            m = by_model.setdefault((model, provider), {"model_id": model, "provider_id": provider, "total_cost": 0.0,
                                            "total_tokens": uc.empty_tokens(), "message_count": 0})
            day["cost"] += cost
            day["tokens"] += fresh + output
            day["messages"] += calls
            m["total_cost"] += cost
            m["message_count"] += calls
            for k, v in zip(_SPLIT, (fresh, output, cr, cw)):
                for into in (total, day["total_tokens"], m["total_tokens"]):
                    into[k] += v
        owner = {s: (self.runtime[s], root) for s, root in self.root.items()}
        touched = {owner.get(s) for (s,) in self.db.execute(
            "select session from session_files join files on id=file where mtime_us>=?", (w.start * 1000,))}
        per: dict[tuple, list] = {}
        for s, calls, tokens, cost, first, unknown in self.usage(
                w, "session,sum(calls),sum(fresh+output),coalesce(sum(cost),0.0),min(first_us),sum(calls)-sum(priced)", "group by 1"):
            unpriced += unknown if self.runtime[s] in self._priced else 0
            row = per.setdefault(owner[s], [0, 0, 0.0, first])
            row[0] += calls
            row[1] += tokens
            row[2] += cost
            row[3] = min(row[3], first)
        touched = (touched | per.keys()) - {None}
        largest = sorted((i for i in per.items() if i[1][0]), key=lambda i: -i[1][1])[:10]
        titles = {}
        for runtime, root, title in self.db.execute(
                "select s.runtime,coalesce(p.native,s.native),coalesce(p.title,s.title) from sessions s left join sessions p"
                " on p.id=s.parent where s.id in (select value from json_each(?))",
                (json.dumps([s for s, key in owner.items() if key in {k for k, _ in largest}]),)):
            titles[runtime, root] = titles.get((runtime, root)) or title
        rt = sorted(us / 1_000_000 for (us,) in self.replies(w, "at-asked") if 0 <= us <= _RESPONSE_LIMIT_US)
        n = len(rt)
        stats = ({"avg": round(sum(rt) / n, 3), "median": round(rt[n // 2], 3), "p95": round(rt[min(n - 1, int(n * 0.95))], 3),
                  "min": round(rt[0], 3), "max": round(rt[-1], 3), "count": n} if n else
                 {"avg": 0, "median": 0, "p95": 0, "min": 0, "max": 0, "count": 0})
        empty = {"cost": 0.0, "tokens": 0, "messages": 0}
        daily = [{"date": d, **by_day.get(d, {**empty, "total_tokens": uc.empty_tokens()})} for d in w.axis(days)]
        for row in daily:
            row["cost"] = round(row["cost"], 6)
        for m in by_model.values():
            m["total_cost"] = round(m["total_cost"], 6)
        flat = total["input"] + total["output"] + total["reasoning"]
        return {"total_cost": round(total_cost, 6), "total_tokens": total, "total_sessions": len(touched),
                "total_messages": users + calls_n, "avg_tokens_per_session": round(flat / len(touched), 2) if touched else 0,
                "avg_response_time": stats["avg"],
                "by_model": sorted(by_model.values(), key=lambda m: m["message_count"], reverse=True),
                "by_session": [{"session_id": root, "title": titles.get((runtime, root)) or "Untitled Session",
                                "total_cost": round(c, 6), "total_tokens": t, "message_count": k,
                                "time_created": _iso_ms(first), **({"runtime": runtime} if label else {})}
                               for (runtime, root), (k, t, c, first) in largest],
                "daily": daily, "response_time": stats,
                **({"unpriced_messages": unpriced} if self._priced else {})}

    def aggregate_for_sync(self, *, since_date: Optional[str] = None) -> dict:
        """The daily report's days (UTC), as ``usage_common.aggregate_for_sync`` answers them."""
        w = Window({"start": since_date} if since_date else {})
        usage = self.usage(w, "session," + _USAGE, "group by 1,2,3,4 order by min(first_us)")
        if not usage:
            return {"__session_dates__": {}, "__parse_errors__": []} if self.rows else {"__session_dates__": {}}
        days: dict[str, dict] = {}
        seen: dict[str, set] = defaultdict(set)
        for s, d, model, provider, prompts, calls, fresh, output, cr, cw, cost, *_ in usage:
            key = _day(d)
            seen[key].add(self.root[s])
            day = days.get(key)
            if day is None:
                day = days[key] = {"report_date": key, **dict.fromkeys(_SYNC_TOKENS, 0), **dict.fromkeys(_SYNC_COSTS, 0.0),
                                   "total_messages": 0, "total_sessions": 0, "total_tool_calls": 0, "model_usage": {}, "tool_usage": []}
            for k, v in zip(_SYNC_TOKENS, (fresh, output, cr, cw, fresh + output + cr + cw)):
                day[k] += v
            day["total_cost"] += cost
            day["total_messages"] += prompts + calls
            if calls:
                m = day["model_usage"].setdefault((provider, model), {"provider": provider, "model": model, "calls": 0,
                                                                      "tokens": 0, "cost": 0.0})
                m["calls"] += calls
                m["tokens"] += fresh + output + cr + cw
                m["cost"] += cost
        for d, name, n in self.tools(w, "day,name,sum(calls)", "group by 1,2 order by 3 desc,min(first_us)"):
            day = days[_day(d)]
            day["total_tool_calls"] += n
            day["tool_usage"].append({"name": name, "count": n})
        for day in days.values():
            day["total_cost"] = round(day["total_cost"], 8)
            day["model_usage"] = list(day["model_usage"].values())
        return {**days, "__session_dates__": {d: len(v) for d, v in seen.items()}}

    sync_payload = aggregate_for_sync


_SYNC_TOKENS = ("total_input_tokens", "total_output_tokens", "total_cache_read_tokens", "total_cache_write_tokens", "total_tokens")
_SYNC_COSTS = ("total_cost", "input_cost", "output_cost", "cache_read_cost", "cache_write_cost")


def _tool_usage(rows: list[tuple]) -> dict:
    tools = sorted(({"name": n, "count": c} for n, c in rows), key=lambda t: -t["count"])
    return {"totalCalls": sum(t["count"] for t in tools), "uniqueTools": len(tools), "tools": tools}


def _empty(first: int, last: int) -> dict:
    return {"sessionId": "", "sessionFile": "", "firstActivity": first, "lastActivity": last, "durationMs": None,
            "activityDates": {}, "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
            "totalCost": 0.0, "inputCost": 0.0, "outputCost": 0.0, "cacheReadCost": 0.0, "cacheWriteCost": 0.0,
            "missingCostEntries": 0, "dailyBreakdown": {}, "dailyMessageCounts": {}, "dailyLatency": {}, "dailyModelUsage": {},
            "messageCounts": {"total": 0, "user": 0, "assistant": 0, "toolCalls": 0, "toolResults": 0, "errors": 0},
            "toolUsage": {}, "modelUsage": {}}


def _messages(o: dict, d: int, user: int, assistant: int, tools: int, errors: int) -> None:
    x = o["dailyMessageCounts"].get(d)
    if x is None:
        x = o["dailyMessageCounts"][d] = {"date": _day(d), "total": 0, "user": 0, "assistant": 0, "toolCalls": 0,
                                          "toolResults": 0, "errors": 0}
    x["user"] += user
    x["assistant"] += assistant
    x["total"] += user + assistant
    x["toolCalls"] += tools
    x["toolResults"] += tools
    x["errors"] += errors


def _together(parts) -> dict:
    """Sessions' gathered rows added up as one."""
    parts = list(parts)
    out = _empty(min(o["firstActivity"] for o in parts), max(o["lastActivity"] for o in parts))
    for o in parts:
        for k in _SUMS:
            out[k] += o[k]
        out["activityDates"].update(o["activityDates"])
        for into, rows in ((out["messageCounts"], o["messageCounts"]), (out["toolUsage"], o["toolUsage"])):
            for k, v in rows.items():
                into[k] = into.get(k, 0) + v
        for d, v in o["dailyLatency"].items():
            out["dailyLatency"].setdefault(d, []).extend(v)
        for name in ("dailyBreakdown", "dailyMessageCounts", "dailyModelUsage"):
            _add_rows(out[name], o[name])
        for k, v in o["modelUsage"].items():
            have = out["modelUsage"].get(k)
            if have is None:
                out["modelUsage"][k] = {**v, "totals": dict(v["totals"])}
            else:
                have["count"] += v["count"]
                for n, x in v["totals"].items():
                    have["totals"][n] += x
    return out


def _add_rows(into: dict, rows: dict) -> None:
    for key, row in rows.items():
        have = into.get(key)
        if have is None:
            into[key] = dict(row)
        else:
            for k in _ADDED:
                if k in row:
                    have[k] += row[k]


_SUMS = ("input", "output", "cacheRead", "cacheWrite", "totalTokens", "totalCost", "missingCostEntries")
_ADDED = ("tokens", "cost", "count", "total", "user", "assistant", "toolCalls", "toolResults", "errors")


def _finish(o: dict, session: str, file: str, detail: bool = True) -> dict:
    """The gathered rows as the wire has them: lists in date order."""
    first, last = o["firstActivity"] // 1000, o["lastActivity"] // 1000
    o["sessionId"], o["sessionFile"], o["firstActivity"], o["lastActivity"] = session, file, first, last
    o["durationMs"] = last - first if first and last else None
    o["activityDates"] = [_day(d) for d in sorted(o["activityDates"])]
    o["totalCost"] = round(o["totalCost"], 6)
    for k in ("dailyBreakdown", "dailyMessageCounts"):
        o[k] = [v for _d, v in sorted(o[k].items())]
    o["dailyModelUsage"] = [v for _k, v in sorted(o["dailyModelUsage"].items(), key=lambda i: i[0][0])]
    if detail:
        o["latency"] = uc._latency_stats([ms for v in o["dailyLatency"].values() for ms in v])
    o["dailyLatency"] = [{"date": _day(d), **uc._latency_stats(v)} for d, v in sorted(o["dailyLatency"].items())]
    o["modelUsage"] = list(o["modelUsage"].values())
    o["messageCounts"]["total"] = o["messageCounts"]["user"] + o["messageCounts"]["assistant"]
    o["messageCounts"]["toolResults"] = o["messageCounts"]["toolCalls"]
    o["toolUsage"] = _tool_usage(list(o["toolUsage"].items()))
    return o
