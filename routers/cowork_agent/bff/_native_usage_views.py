"""On-demand project and Space presentation for runtimes with native usage views.

These surfaces historically combine session-index counters with observed events.
The global native usage routes have a different contract.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from ._visualizer_presenter import zero_filled_dates
from ._visualizer_models import (
    AnalyticsStats,
    DailyBreakdownEntry,
    DailyCostEntry,
    CostAndTokensEntry,
    MessageCounts,
    MessagesEntry,
    ModelUsageEntry,
    ModelUsageWithTotals,
    PerformanceEntry,
    SessionCostSummary,
    SessionListItem,
    TokenTotals,
    ToolUsage,
    ToolUsageEntry,
    UsageAnalyticsResponse,
    UsageSummaryCardResponse,
)


def date_from_ms(epoch_ms: Optional[int]) -> Optional[str]:
    if not epoch_ms:
        return None
    return (
        datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
        .strftime("%Y-%m-%d")
    )


def rolling_key_for(days: int) -> str:
    return "30d" if days > 7 else "7d"


def provider_for_model(stats: dict, model: str) -> str:
    return stats["providers"].get(model, "")


def row_total_tokens(usage: dict) -> int:
    return (
        int(usage.get("input_tokens", 0) or 0)
        + int(usage.get("output_tokens", 0) or 0)
        + int(usage.get("cache_read_input_tokens", 0) or 0)
        + int(usage.get("cache_creation_input_tokens", 0) or 0)
    )


def by_day_from_stats(stats: dict) -> dict[str, dict]:
    bd = stats.get("by_day")
    return bd if isinstance(bd, dict) else {}


def tokens_from_stats(stats: dict, days: int) -> int:
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    t = rolling.get("tokens") or {}
    return int(t.get("input", 0) or 0) + int(t.get("output", 0) or 0)


def _by_model_from_stats(stats: dict, days: int) -> dict[str, dict]:
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    by_model = rolling.get("by_model") or {}
    out: dict[str, dict] = {}
    if isinstance(by_model, dict):
        for model, t in by_model.items():
            if not isinstance(t, dict):
                continue
            inp = int(t.get("input", 0) or 0)
            outp = int(t.get("output", 0) or 0)
            if inp + outp <= 0:
                continue
            out[str(model)] = {"input": inp, "output": outp}
    return out


def model_call_counts_from_by_day(by_day: dict[str, dict], dates: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in dates:
        day = by_day.get(d) or {}
        bm = (day.get("by_model") or {}) if isinstance(day, dict) else {}
        if not isinstance(bm, dict):
            continue
        for model, entry in bm.items():
            if not isinstance(entry, dict):
                continue
            counts[str(model)] = counts.get(str(model), 0) + int(entry.get("count", 0) or 0)
    return counts


def model_usage_entries(stats: dict, days: int) -> list[ModelUsageEntry]:
    by_day = by_day_from_stats(stats)
    counts = model_call_counts_from_by_day(by_day, zero_filled_dates(days))
    entries = [
        ModelUsageEntry(
            model=model,
            provider=provider_for_model(stats, model),
            calls=int(counts.get(model, 0)),
            tokens=t["input"] + t["output"],
            cost=0.0,
        )
        for model, t in _by_model_from_stats(stats, days).items()
    ]
    entries.sort(key=lambda e: e.tokens, reverse=True)
    return entries


def model_usage_with_totals(stats: dict, days: int) -> list[ModelUsageWithTotals]:
    by_day = by_day_from_stats(stats)
    counts = model_call_counts_from_by_day(by_day, zero_filled_dates(days))
    entries: list[ModelUsageWithTotals] = []
    for model, t in _by_model_from_stats(stats, days).items():
        total = t["input"] + t["output"]
        entries.append(
            ModelUsageWithTotals(
                provider=provider_for_model(stats, model),
                model=model,
                count=int(counts.get(model, 0)),
                totals=TokenTotals(
                    input=t["input"],
                    output=t["output"],
                    cacheRead=0,
                    cacheWrite=0,
                    totalTokens=total,
                    totalCost=0.0,
                    inputCost=0.0,
                    outputCost=0.0,
                    cacheReadCost=0.0,
                    cacheWriteCost=0.0,
                    missingCostEntries=0,
                ),
            )
        )
    entries.sort(key=lambda e: e.totals.totalTokens, reverse=True)
    return entries


def tool_usage_from_stats(stats: dict, days: int) -> ToolUsage:
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    by_tool = rolling.get("by_tool") or {}
    tools: list[ToolUsageEntry] = []
    if isinstance(by_tool, dict):
        for name, count in by_tool.items():
            n = int(count or 0)
            if n <= 0:
                continue
            tools.append(ToolUsageEntry(name=str(name), count=n))
    tools.sort(key=lambda t: t.count, reverse=True)
    total = sum(t.count for t in tools)
    return ToolUsage(totalCalls=total, uniqueTools=len(tools), tools=tools)


def performance_entry_for_day(date: str, day: dict) -> PerformanceEntry:
    lat = (day.get("latency") or {}) if isinstance(day, dict) else {}
    count = int(lat.get("count", 0) or 0)
    if count <= 0:
        return PerformanceEntry(date=date, avgMs=0, p95Ms=0, minMs=0, maxMs=0)
    sample = sorted(int(x) for x in (lat.get("p95_sample") or []))
    if sample:
        idx = max(0, int(0.95 * (len(sample) - 1)))
        p95 = sample[idx]
    else:
        p95 = 0
    avg = int(int(lat.get("sum_ms", 0) or 0) / count)
    return PerformanceEntry(
        date=date,
        avgMs=avg,
        p95Ms=p95,
        minMs=int(lat.get("min_ms", 0) or 0),
        maxMs=int(lat.get("max_ms", 0) or 0),
    )


def avg_latency_ms_from_by_day(by_day: dict[str, dict]) -> int:
    total_sum = 0
    total_count = 0
    for day in by_day.values():
        if not isinstance(day, dict):
            continue
        lat = day.get("latency") or {}
        if not isinstance(lat, dict):
            continue
        c = int(lat.get("count", 0) or 0)
        if c <= 0:
            continue
        total_sum += int(lat.get("sum_ms", 0) or 0)
        total_count += c
    return int(total_sum / total_count) if total_count else 0


def cost_and_tokens_for_dates(by_day: dict[str, dict], dates: list[str]) -> list[CostAndTokensEntry]:
    out: list[CostAndTokensEntry] = []
    for d in dates:
        day = by_day.get(d) or {}
        tk = (day.get("tokens") or {}) if isinstance(day, dict) else {}
        out.append(CostAndTokensEntry(
            date=d,
            tokens=int(tk.get("input", 0) or 0) + int(tk.get("output", 0) or 0),
            cost=0.0,
        ))
    return out


def messages_for_dates(by_day: dict[str, dict], dates: list[str]) -> list[MessagesEntry]:
    out: list[MessagesEntry] = []
    for d in dates:
        day = by_day.get(d) or {}
        msgs = (day.get("messages") or {}) if isinstance(day, dict) else {}
        out.append(MessagesEntry(
            date=d,
            total=int(msgs.get("total", 0) or 0),
            user=int(msgs.get("user", 0) or 0),
            assistant=int(msgs.get("assistant", 0) or 0),
            toolCalls=int(msgs.get("toolCalls", 0) or 0),
        ))
    return out


def performance_for_dates(by_day: dict[str, dict], dates: list[str]) -> list[PerformanceEntry]:
    return [performance_entry_for_day(d, by_day.get(d) or {}) for d in dates]


def _bucket_daily_cost(
    sessionslist: dict[str, dict], *, days: int
) -> list[DailyCostEntry]:
    buckets: dict[str, dict[str, int | float]] = {}
    for row in sessionslist.values():
        d = date_from_ms(row.get("updatedAt"))
        if d is None:
            continue
        b = buckets.setdefault(d, {"cost": 0.0, "tokens": 0, "messages": 0})
        usage = row.get("usage") or {}
        b["tokens"] += int(usage.get("input_tokens", 0) or 0)
        b["tokens"] += int(usage.get("output_tokens", 0) or 0)
        b["messages"] += int(row.get("messageCount", 0) or 0)

    out: list[DailyCostEntry] = []
    for date_str in zero_filled_dates(days):
        b = buckets.get(date_str, {"cost": 0.0, "tokens": 0, "messages": 0})
        out.append(
            DailyCostEntry(
                date=date_str,
                cost=round(float(b["cost"]), 6),
                tokens=int(b["tokens"]),
                messages=int(b["messages"]),
            )
        )
    return out


def _message_counts_for_row(row: dict) -> MessageCounts:
    by_role_raw = row.get("messageCountByRole")
    by_role = by_role_raw if isinstance(by_role_raw, dict) else {}
    return MessageCounts(
        total=int(row.get("messageCount", 0) or 0),
        user=int(by_role.get("user", 0) or 0),
        assistant=int(by_role.get("assistant", 0) or 0),
        toolCalls=int(row.get("toolCallCount", 0) or 0),
        toolResults=int(by_role.get("toolResults", 0) or 0),
        errors=int(by_role.get("errors", 0) or 0),
    )


def _tool_usage_for_session(stats: dict, native_session_id: str) -> ToolUsage:
    if not native_session_id:
        return ToolUsage(totalCalls=0, uniqueTools=0, tools=[])
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id) or {}
    tools_raw = row.get("tools") if isinstance(row, dict) else None
    if not isinstance(tools_raw, dict):
        return ToolUsage(totalCalls=0, uniqueTools=0, tools=[])
    entries = [
        ToolUsageEntry(name=str(n), count=int(c or 0))
        for n, c in tools_raw.items() if int(c or 0) > 0
    ]
    entries.sort(key=lambda t: t.count, reverse=True)
    total = sum(t.count for t in entries)
    return ToolUsage(totalCalls=total, uniqueTools=len(entries), tools=entries)


def _model_usage_for_session(
    stats: dict, native_session_id: str
) -> list[ModelUsageWithTotals]:
    if not native_session_id:
        return []
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id) or {}
    bm = row.get("by_model") if isinstance(row, dict) else None
    if not isinstance(bm, dict):
        return []
    entries: list[ModelUsageWithTotals] = []
    for model, t in bm.items():
        if not isinstance(t, dict):
            continue
        inp = int(t.get("input", 0) or 0)
        outp = int(t.get("output", 0) or 0)
        if inp + outp <= 0:
            continue
        entries.append(ModelUsageWithTotals(
            provider=provider_for_model(stats, str(model)),
            model=str(model),
            count=0,  # stats.by_session.by_model carries tokens only
            totals=TokenTotals(
                input=inp, output=outp,
                cacheRead=0, cacheWrite=0, totalTokens=inp + outp,
                totalCost=0.0, inputCost=0.0, outputCost=0.0,
                cacheReadCost=0.0, cacheWriteCost=0.0, missingCostEntries=0,
            ),
        ))
    entries.sort(key=lambda e: e.totals.totalTokens, reverse=True)
    return entries


def _daily_breakdown_for_dates(
    by_day: dict[str, dict], dates: list[str]
) -> list[DailyBreakdownEntry]:
    out: list[DailyBreakdownEntry] = []
    for d in dates:
        day = by_day.get(d) or {}
        tk = (day.get("tokens") or {}) if isinstance(day, dict) else {}
        out.append(DailyBreakdownEntry(
            date=d,
            tokens=int(tk.get("input", 0) or 0) + int(tk.get("output", 0) or 0),
            cost=0.0,
        ))
    return out


def _duration_ms_for_session(stats: dict, native_session_id: str) -> Optional[int]:
    if not native_session_id:
        return None
    by_session = stats.get("by_session") or {}
    row = by_session.get(native_session_id)
    if not isinstance(row, dict):
        return None
    d = row.get("duration_ms")
    return int(d) if isinstance(d, (int, float)) else None


def _activity_dates(first_ms: Optional[int], last_ms: Optional[int]) -> list[str]:
    if not first_ms or not last_ms:
        return []
    from datetime import timedelta
    if last_ms < first_ms:
        last_ms = first_ms
    start = datetime.fromtimestamp(first_ms / 1000, tz=timezone.utc).date()
    end = datetime.fromtimestamp(last_ms / 1000, tz=timezone.utc).date()
    n = (end - start).days
    return [(start + timedelta(days=i)).isoformat() for i in range(n + 1)]


def list_item(composite_key: str, row: dict, *, project_id: Optional[str]) -> SessionListItem:
    usage = row.get("usage") or {}
    native = row.get("nativeSessionId") or ""
    return SessionListItem(
        sessionId=composite_key,
        sessionFile=f"{native}.jsonl" if native else "",
        messageCount=int(row.get("messageCount", 0) or 0),
        totalTokens=row_total_tokens(usage),
        totalCost=0.0,
        firstActivity=row.get("firstActivity"),
        lastActivity=row.get("lastActivity") or row.get("updatedAt"),
        projectId=project_id,
    )


def session(composite_key: str, row: dict, stats: dict, workspace: bool) -> SessionCostSummary:
    usage = row.get("usage") or {}
    inp = int(usage.get("input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)
    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    cache_write = int(usage.get("cache_creation_input_tokens", 0) or 0)
    total = inp + out + cache_read + cache_write
    native = row.get("nativeSessionId") or ""
    first_act = row.get("firstActivity") or row.get("updatedAt")
    last_act = row.get("lastActivity") or row.get("updatedAt")

    duration_ms: Optional[int] = None
    dates: list[str] = []
    daily_breakdown: list[DailyBreakdownEntry] = []
    if not workspace:
        duration_ms = _duration_ms_for_session(stats, native)
        dates = _activity_dates(first_act, last_act)
        if dates:
            daily_breakdown = _daily_breakdown_for_dates(
                by_day_from_stats(stats), dates,
            )

    return SessionCostSummary(
        sessionId=composite_key,
        sessionFile=f"{native}.jsonl" if native else "",
        firstActivity=first_act,
        lastActivity=last_act,
        durationMs=duration_ms,
        activityDates=dates,
        input=inp,
        output=out,
        cacheRead=cache_read,
        cacheWrite=cache_write,
        totalTokens=total,
        totalCost=0.0,
        inputCost=0.0,
        outputCost=0.0,
        cacheReadCost=0.0,
        cacheWriteCost=0.0,
        missingCostEntries=0,
        dailyBreakdown=daily_breakdown,
        dailyLatency=[],
        dailyModelUsage=[],
        messageCounts=_message_counts_for_row(row),
        toolUsage=_tool_usage_for_session(stats, native),
        modelUsage=[] if workspace else _model_usage_for_session(stats, native),
    )


def _response_time_stats_from_by_day(by_day: dict[str, dict]) -> dict:
    pool: list[int] = []
    sum_ms = 0
    count = 0
    min_ms_overall: Optional[int] = None
    max_ms_overall = 0
    for day in by_day.values():
        if not isinstance(day, dict):
            continue
        lat = day.get("latency") or {}
        if not isinstance(lat, dict):
            continue
        c = int(lat.get("count", 0) or 0)
        if c <= 0:
            continue
        count += c
        sum_ms += int(lat.get("sum_ms", 0) or 0)
        dmin = int(lat.get("min_ms", 0) or 0)
        dmax = int(lat.get("max_ms", 0) or 0)
        if dmin > 0 and (min_ms_overall is None or dmin < min_ms_overall):
            min_ms_overall = dmin
        if dmax > max_ms_overall:
            max_ms_overall = dmax
        sample = lat.get("p95_sample") or []
        if isinstance(sample, list):
            pool.extend(int(x) for x in sample if isinstance(x, (int, float)))
    if count == 0:
        return {"avg": 0.0, "median": 0.0, "p95": 0.0,
                "min": 0.0, "max": 0.0, "count": 0}
    avg_s = (sum_ms / count) / 1000.0
    pool.sort()
    if pool:
        median_s = pool[len(pool) // 2] / 1000.0
        p95_s = pool[max(0, int(0.95 * (len(pool) - 1)))] / 1000.0
    else:
        median_s = 0.0
        p95_s = 0.0
    return {
        "avg":    round(avg_s, 3),
        "median": round(median_s, 3),
        "p95":    round(p95_s, 3),
        "min":    round((min_ms_overall or 0) / 1000.0, 3),
        "max":    round(max_ms_overall / 1000.0, 3),
        "count":  count,
    }


def dashboard(sessionslist, stats, days):
    rolling = (stats.get("rolling") or {}).get(rolling_key_for(days)) or {}
    roll_tokens = rolling.get("tokens") or {}
    tot_in = int(roll_tokens.get("input", 0) or 0)
    tot_out = int(roll_tokens.get("output", 0) or 0)
    tot_cr = tot_cw = 0
    tot_msg = 0
    for row in sessionslist.values():
        usage = row.get("usage") or {}
        tot_cr += int(usage.get("cache_read_input_tokens", 0) or 0)
        tot_cw += int(usage.get("cache_creation_input_tokens", 0) or 0)
        tot_msg += int(row.get("messageCount", 0) or 0)

    total_sessions = len(sessionslist)
    total_tokens_sum = tot_in + tot_out + tot_cr + tot_cw
    avg_tokens_per_session = (
        round(total_tokens_sum / total_sessions, 2) if total_sessions else 0.0
    )

    by_model_raw = rolling.get("by_model") or {}
    by_day = by_day_from_stats(stats)
    model_dates = zero_filled_dates(days)
    model_call_counts = model_call_counts_from_by_day(by_day, model_dates)
    by_model: list[dict] = []
    for model, t in by_model_raw.items():
        if not isinstance(t, dict):
            continue
        m_in = int(t.get("input", 0) or 0)
        m_out = int(t.get("output", 0) or 0)
        if m_in + m_out <= 0:
            continue  # skip <synthetic> and other zero-token rows
        by_model.append({
            "model_id": str(model),
            "provider_id": provider_for_model(stats, str(model)),
            "total_cost": 0.0,  # no pricing table
            "total_tokens": {
                "input": m_in,
                "output": m_out,
                "reasoning": 0,
                "cache_read": 0,
                "cache_write": 0,
            },
            "message_count": int(model_call_counts.get(str(model), 0)),
        })
    by_model.sort(key=lambda m: m["total_tokens"]["input"] + m["total_tokens"]["output"], reverse=True)

    session_rows: list[dict] = []
    for composite_key, row in sessionslist.items():
        usage = row.get("usage") or {}
        total = row_total_tokens(usage)
        first = row.get("firstActivity") or row.get("updatedAt")
        time_created = (
            datetime.fromtimestamp(first / 1000, tz=timezone.utc).isoformat()
            if isinstance(first, int) and first > 0 else ""
        )
        session_rows.append({
            "session_id": composite_key,
            "title": row.get("_project_id") or composite_key,
            "total_cost": 0.0,
            "total_tokens": total,
            "message_count": int(row.get("messageCount", 0) or 0),
            "time_created": time_created,
        })
    session_rows.sort(key=lambda s: s["total_tokens"], reverse=True)
    by_session = session_rows[:10]

    by_day = by_day_from_stats(stats)
    daily: list[dict] = []
    for d in zero_filled_dates(days):
        day = by_day.get(d) or {}
        tk = (day.get("tokens") or {}) if isinstance(day, dict) else {}
        msgs = (day.get("messages") or {}) if isinstance(day, dict) else {}
        daily.append({
            "date": d,
            "cost": 0.0,
            "tokens": int(tk.get("input", 0) or 0) + int(tk.get("output", 0) or 0),
            "messages": int(msgs.get("total", 0) or 0),
        })

    rt_stats = _response_time_stats_from_by_day(by_day)

    return {
        "total_cost": 0.0,
        "total_tokens": {
            "input": tot_in,
            "output": tot_out,
            "reasoning": 0,
            "cache_read": tot_cr,
            "cache_write": tot_cw,
        },
        "total_sessions": total_sessions,
        "total_messages": tot_msg,
        "avg_tokens_per_session": avg_tokens_per_session,
        "avg_response_time": rt_stats["avg"],
        "by_model": by_model,
        "by_session": by_session,
        "daily": daily,
        "response_time": rt_stats,
    }


def card(sessionslist, tokens, days):
    return UsageSummaryCardResponse(
        days=days, totalCost=0.0, totalTokens=tokens,
        totalMessages=sum(row.get('messageCount') or 0 for row in sessionslist.values()),
        dailyCost=_bucket_daily_cost(sessionslist, days=days),
    )


def analytics(sessionslist, stats, window_days):
    total_tokens = tokens_from_stats(stats, window_days)
    total_messages = sum(int(r.get("messageCount", 0) or 0) for r in sessionslist.values())

    dates = zero_filled_dates(window_days)
    by_day = by_day_from_stats(stats)

    return UsageAnalyticsResponse(
        stats=AnalyticsStats(
            totalCost=0.0,
            totalTokens=total_tokens,
            totalMessages=total_messages,
            avgLatencyMs=avg_latency_ms_from_by_day(by_day),
        ),
        costAndTokens=cost_and_tokens_for_dates(by_day, dates),
        messages=messages_for_dates(by_day, dates),
        performance=performance_for_dates(by_day, dates),
        toolUsage=tool_usage_from_stats(stats, window_days),
        modelUsage=model_usage_entries(stats, window_days),
    )


def summary(sessionslist, stats, days, workspace):
    summary_window_days = days or 30
    per_session = [session(k, r, stats, workspace) for k, r in sessionslist.items()]
    inp = sum(s.input for s in per_session)
    out = sum(s.output for s in per_session)
    cr = sum(s.cacheRead for s in per_session)
    cw = sum(s.cacheWrite for s in per_session)
    first_act = min((s.firstActivity for s in per_session if s.firstActivity), default=None)
    last_act = max((s.lastActivity for s in per_session if s.lastActivity), default=None)
    agg_msg = MessageCounts(
        total=sum(s.messageCounts.total for s in per_session),
        user=sum(s.messageCounts.user for s in per_session),
        assistant=sum(s.messageCounts.assistant for s in per_session),
        toolCalls=sum(s.messageCounts.toolCalls for s in per_session),
        toolResults=sum(s.messageCounts.toolResults for s in per_session),
        errors=sum(s.messageCounts.errors for s in per_session),
    )

    activity_dates = [] if workspace else _activity_dates(first_act, last_act)
    return SessionCostSummary(
        sessionId="all-projects" if workspace else "all",
        sessionFile=f"{len(per_session)} files",
        firstActivity=first_act,
        lastActivity=last_act,
        durationMs=None,
        activityDates=activity_dates,
        input=inp, output=out, cacheRead=cr, cacheWrite=cw,
        totalTokens=inp + out + cr + cw,
        totalCost=0.0, inputCost=0.0, outputCost=0.0,
        cacheReadCost=0.0, cacheWriteCost=0.0, missingCostEntries=0,
        dailyBreakdown=_daily_breakdown_for_dates(by_day_from_stats(stats), activity_dates),
        dailyLatency=[], dailyModelUsage=[],
        messageCounts=agg_msg,
        toolUsage=tool_usage_from_stats(stats, summary_window_days),
        modelUsage=model_usage_with_totals(stats, summary_window_days),
        sessionCount=len(per_session),
        sessions=per_session,
    )
