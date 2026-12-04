"""Read-time rollups of native adapter events for project and Space usage views."""
import hashlib
import json
import random
from itertools import chain
from datetime import datetime, timezone

from services.cowork_agent.visualizer.ingest.events import (
    MessageObserved, ToolUseObserved, UsageObserved,
)

_LATENCY_RESERVOIR_CAP = 100


def _iso_to_dt(ts: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return None


def _empty_window() -> dict:
    return {
        "tokens":         {"input": 0, "output": 0},
        "by_model":       {},
        "by_tool":        {},
        "files_edited":   0,
        "sessions":       0,
        "active_minutes": 0,
    }


def _empty_day_bucket() -> dict:
    """Shape of one retained native ``by_day`` entry. The ``latency`` sub-block is created
    lazily on the first sample (most days have no latency data when
    the source can't derive it), so it isn't seeded here.
    """
    return {
        "tokens":   {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
        "messages": {"total": 0, "user": 0, "assistant": 0,
                     "toolCalls": 0, "toolResults": 0, "errors": 0},
        "by_model": {},  # {model: {input, output, count}}
    }


def _empty_latency() -> dict:
    return {
        "count":      0,
        "sum_ms":     0,
        "min_ms":     0,
        "max_ms":     0,
        "p95_sample": [],
    }


def _accumulate_latency(lat: dict, latency_ms: int) -> None:
    """In-place: add one latency sample to a day's latency block.

    Reservoir sampling for ``p95_sample`` (Vitter R algorithm):
    while the reservoir isn't full, append. Once full, accept with
    probability cap/count and overwrite a random slot. Keeps the
    sample distribution unbiased across the whole day's events,
    bounded memory regardless of traffic volume."""
    n = int(lat["count"]) + 1
    lat["count"] = n
    lat["sum_ms"] = int(lat["sum_ms"]) + int(latency_ms)
    if n == 1:
        lat["min_ms"] = int(latency_ms)
        lat["max_ms"] = int(latency_ms)
    else:
        if latency_ms < int(lat["min_ms"]):
            lat["min_ms"] = int(latency_ms)
        if latency_ms > int(lat["max_ms"]):
            lat["max_ms"] = int(latency_ms)
    sample = lat["p95_sample"]
    if len(sample) < _LATENCY_RESERVOIR_CAP:
        sample.append(int(latency_ms))
    else:
        i = random.randint(0, n - 1)
        if i < _LATENCY_RESERVOIR_CAP:
            sample[i] = int(latency_ms)


def _merge_day_bucket(into: dict, src: dict) -> None:
    """Sum one day_bucket into another in place."""
    src_tokens = src.get("tokens") or {}
    for k in ("input", "output", "cache_read", "cache_write"):
        into["tokens"][k] += int(src_tokens.get(k, 0) or 0)
    src_msgs = src.get("messages") or {}
    for k in ("total", "user", "assistant", "toolCalls", "toolResults", "errors"):
        into["messages"][k] += int(src_msgs.get(k, 0) or 0)
    src_models = src.get("by_model") or {}
    if isinstance(src_models, dict):
        for model, mt in src_models.items():
            if not isinstance(mt, dict):
                continue
            bm = into["by_model"].setdefault(model, {"input": 0, "output": 0, "count": 0})
            bm["input"]  += int(mt.get("input", 0) or 0)
            bm["output"] += int(mt.get("output", 0) or 0)
            bm["count"]  += int(mt.get("count", 0) or 0)
    src_lat = src.get("latency")
    if isinstance(src_lat, dict) and int(src_lat.get("count", 0) or 0) > 0:
        dst_lat = into.get("latency")
        if dst_lat is None:
            dst_lat = {
                "count":      int(src_lat.get("count", 0) or 0),
                "sum_ms":     int(src_lat.get("sum_ms", 0) or 0),
                "min_ms":     int(src_lat.get("min_ms", 0) or 0),
                "max_ms":     int(src_lat.get("max_ms", 0) or 0),
                "p95_sample": list(src_lat.get("p95_sample") or [])[:_LATENCY_RESERVOIR_CAP],
            }
            into["latency"] = dst_lat
        else:
            dst_lat["count"]  += int(src_lat.get("count", 0) or 0)
            dst_lat["sum_ms"] += int(src_lat.get("sum_ms", 0) or 0)
            sm = int(src_lat.get("min_ms", 0) or 0)
            if sm > 0 and (dst_lat["min_ms"] == 0 or sm < dst_lat["min_ms"]):
                dst_lat["min_ms"] = sm
            xm = int(src_lat.get("max_ms", 0) or 0)
            if xm > dst_lat["max_ms"]:
                dst_lat["max_ms"] = xm
            samples = src_lat["p95_sample"]
            total = dst_lat["count"]
            if total <= _LATENCY_RESERVOIR_CAP:
                dst_lat["p95_sample"].extend(samples)
            else:
                # Draw from each session in proportion to its full observation count.
                # Keep the same pooled sample on repeat reads of the same observations.
                rng = random.Random(total)
                count = sum(i < src_lat["count"] for i in rng.sample(range(total), _LATENCY_RESERVOIR_CAP))
                dst_lat["p95_sample"] = (rng.sample(dst_lat["p95_sample"], _LATENCY_RESERVOIR_CAP - count)
                                         + rng.sample(samples, count))


def session_stats(events, previous=None):
    """Compact one observed stream. Keep the same trailing 35 daily buckets as main."""
    totals = {"tokens": {"input": 0, "output": 0}, "by_model": {}, "tools": {}, "duration_ms": 0}
    days = {}
    first = last = None
    if previous:
        saved_last, totals, days = previous
        last = _iso_to_dt(saved_last)
        first = _iso_to_dt(totals.get("first_ts"))
    for event in events:
        ts = _iso_to_dt(event.ts)
        if ts is None:
            continue
        first = first or ts
        last = ts
        date = ts.astimezone(timezone.utc).date().isoformat()
        if date not in days:
            days[date] = _empty_day_bucket()
            if len(days) > 35:
                del days[min(days)]
        day = days.get(date)
        if isinstance(event, UsageObserved):
            for key, value in (("input", event.input_tokens), ("output", event.output_tokens)):
                totals["tokens"][key] += value
                if event.model:
                    totals["by_model"].setdefault(event.model, {"input": 0, "output": 0})[key] += value
                if day:
                    day["tokens"][key] += value
                    if event.model:
                        day["by_model"].setdefault(event.model, {"input": 0, "output": 0, "count": 0})[key] += value
            if day:
                day["tokens"]["cache_read"] += event.cache_read_input_tokens
                day["tokens"]["cache_write"] += event.cache_creation_input_tokens
                if event.model:
                    day["by_model"][event.model]["count"] += 1
                if event.latency_ms is not None:
                    _accumulate_latency(day.setdefault("latency", _empty_latency()), event.latency_ms)
        elif isinstance(event, MessageObserved) and day:
            day["messages"]["total"] += 1
            day["messages"]["user" if event.role == "user" else "assistant"] += 1
        elif isinstance(event, ToolUseObserved):
            if event.tool:
                tools = totals["tools"]
                tools[event.tool] = tools.get(event.tool, 0) + 1
            if day:
                day["messages"]["toolCalls"] += 1
    if first:
        totals["first_ts"] = first.isoformat()
    if first and last and last >= first:
        totals["duration_ms"] = int((last - first).total_seconds() * 1000)
    return last, totals, days


def retained(runtime, rows, *, headline=False):
    """Read one batch of durable session totals, including those with missing sources."""
    from services.telemetry import service
    if not rows:
        return {}
    db = service().store.reader()
    keys = [[r["_project_id"], r["nativeSessionId"]] for r in rows.values()]
    query = ("select u.native, " +
             ("json_extract(u.payload,'$[0]'), json_extract(u.payload,'$[1].tokens.input') + "
              "json_extract(u.payload,'$[1].tokens.output')" if headline else "u.payload") +
             " from json_each(?) k cross join native_project_usage u on u.runtime=? "
             "and u.project=json_extract(k.value,'$[0]') and u.native=json_extract(k.value,'$[1]')")
    result = {}
    for native, *values in db.execute(query, (json.dumps(keys), runtime)):
        if headline:
            result[native] = _iso_to_dt(values[0]), values[1]
        else:
            last, totals, days = json.loads(values[0])
            result[native] = _iso_to_dt(last), totals, days
    return result


def retain(runtime, project, native, groups, *, emit=False):
    """Commit new native observations and their reduction together before cursor publication."""
    from services.telemetry import service
    groups = iter(groups)
    first = next(groups, None)
    if first is None:
        return []
    store = service().store
    scope = runtime, project, native
    published = []
    with store.lock:
        db = store.db
        db.execute("begin immediate")
        try:
            old = db.execute("select payload from native_project_usage where runtime=? and project=? and native=?",
                             scope).fetchone()

            changes_before = db.total_changes

            def unique_events():
                for key, events in chain((first,), groups):
                    digest = hashlib.sha256(key.encode()).digest()
                    if db.execute("insert or ignore into native_project_seen values(?,?,?,?)",
                                  (*scope, digest)).rowcount:
                        for event in events:
                            if emit:
                                published.append(event)
                            yield event

            last, totals, days = session_stats(unique_events(), json.loads(old[0]) if old else None)
            if last is not None and db.total_changes != changes_before:
                value = json.dumps([last.isoformat(), totals, days], separators=(",", ":"))
                db.execute("insert or replace into native_project_usage values(?,?,?,?)", (*scope, value))
            db.execute("commit")
        except BaseException:
            db.execute("rollback")
            raise
    return published


def rollup(sessions):
    now = datetime.now(timezone.utc)
    rolling = {"7d": _empty_window(), "30d": _empty_window()}
    by_session, by_day = {}, {}
    providers = {}
    for native, (last, totals, days), provider in sessions:
        if provider:
            providers.update((model, provider(model)) for model in totals["by_model"])
        if last is None:
            continue
        by_session[native] = totals
        for date, src in days.items():
            _merge_day_bucket(by_day.setdefault(date, _empty_day_bucket()), src)
        age = (now - last).total_seconds()
        for period in (7, 30):
            if age > period * 86400:
                continue
            window = rolling[f"{period}d"]
            for key, value in totals["tokens"].items():
                window["tokens"][key] += value
            for model, values in totals["by_model"].items():
                bucket = window["by_model"].setdefault(model, {"input": 0, "output": 0})
                for key, value in values.items():
                    bucket[key] += value
            for tool, value in totals["tools"].items():
                window["by_tool"][tool] = window["by_tool"].get(tool, 0) + value
    return {"rolling": rolling, "by_day": {d: by_day[d] for d in sorted(by_day)[-35:]},
            "by_session": by_session, "providers": providers}
