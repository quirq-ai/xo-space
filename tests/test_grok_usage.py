"""Grok Build usage over Grok's own ledger (usage.json): fresh input is the
prompt minus its cache hits, cost is ticks at 10**10 per USD (unknown when
absent, never free), a forked session's inherited turns count once, a
sub-agent's session isn't counted again, and a cancelled turn is unreported."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters.grok_build import usage as grok_usage
from services.telemetry import Service, Usage, runtime
from services.telemetry.sessions_view import contribution
from tests.usage_clock import frozen_today

TURN_1 = {"endedAt": "2026-11-26T10:00:30.123456789+00:00", "turnNumber": 1, "primaryModelId": "grok-4",
          "modelUsage": {"grok-4": {"inputTokens": 1000, "cachedReadTokens": 600, "cacheCreationTokens": 100,
                                    "outputTokens": 50, "reasoningTokens": 20, "costUsdTicks": 25_000_000_000}}}
TURN_2 = {"endedAt": "2026-11-27T09:00:20.5+00:00", "turnNumber": 2, "primaryModelId": "grok-4",
          "modelUsage": {"grok-4": {"inputTokens": 500, "cachedReadTokens": 400, "cacheCreationTokens": 0,
                                    "outputTokens": 10}}}     # no costUsdTicks: cost unreported


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp()


def _update(stamp: str, kind: str, **extra) -> dict:
    return {"timestamp": _epoch(stamp), "params": {"update": {"sessionUpdate": kind, **extra}}}


class GrokUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        class FixtureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

        for module in ("services.telemetry.query", "services.telemetry.store",
                       "services.cowork_agent.adapters.usage_common"):
            clock = mock.patch(module + ".datetime", FixtureClock)
            clock.start()
            self.addCleanup(clock.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"GROK_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = Service(self.home / "telemetry.db")
        self.runtime = runtime("grok_build")
        # s1: a turn on 11-26, then a prompt on 11-27 whose turn was cancelled.
        s1 = self.session("s1", "2026-11-26T10:00:00+00:00", turns=[TURN_1], updates=[
            _update("2026-11-26T10:00:00", "user_message_chunk", content={"text": "secret prompt"}),
            _update("2026-11-26T10:00:00", "user_message_chunk", content={"text": "more of it"}),
            _update("2026-11-26T10:00:30", "turn_completed", usage={"inputTokens": 1000}),
            _update("2026-11-27T08:00:00", "user_message_chunk", content={"text": "secret"}),
            _update("2026-11-27T08:00:05", "turn_completed"),
        ])
        # s2: forked from s1, so its ledger and log repeat s1's first turn.
        self.session("s2", "2026-11-27T09:00:00+00:00", parent="s1", turns=[TURN_1, TURN_2], updates=[
            _update("2026-11-26T10:00:00", "user_message_chunk", content={"text": "secret prompt"}),
            _update("2026-11-26T10:00:30", "turn_completed", usage={"inputTokens": 1000}),
            _update("2026-11-27T09:00:00", "user_message_chunk", content={"text": "secret"}),
            _update("2026-11-27T09:00:20", "turn_completed", usage={"inputTokens": 500}),
        ])
        # s3: a sub-agent s1 ran; its usage is already in s1's turn.
        self.session("s3", "2026-11-26T10:00:10+00:00", turns=[
            {**TURN_1, "endedAt": "2026-11-26T10:00:20+00:00", "turnNumber": 1}], updates=[])
        (s1 / "subagents" / "s3").mkdir(parents=True)
        (s1 / "subagents" / "s3" / "meta.json").write_text("{}")

    def session(self, sid: str, created: str, *, turns, updates, parent=None) -> Path:
        folder = self.home / "sessions" / "-work-app" / sid
        folder.mkdir(parents=True)
        summary = {"info": {"id": sid, "cwd": "/work/app"}, "created_at": created, "updated_at": created,
                   "current_model_id": "grok-4", "generated_title": "secret title"}
        if parent:
            summary["parent_session_id"] = parent
        (folder / "summary.json").write_text(json.dumps(summary))
        if turns is not None:
            (folder / "usage.json").write_text(json.dumps({"turns": turns}))
        (folder / "updates.jsonl").write_text("".join(json.dumps(row) + "\n" for row in updates))
        return folder

    def usage(self) -> Usage:
        self.service.reader.refresh([self.runtime])
        return Usage(self.service.store, [self.runtime])

    def test_moving_the_session_directory_preserves_sent_message_counts(self) -> None:
        before = self.usage().analytics(window={"start": "2026-11-01", "end": "2026-11-30"})
        moved = self.home / "moved"
        moved.mkdir()
        (self.home / "sessions").rename(moved / "sessions")
        with mock.patch.dict(os.environ, {"GROK_HOME": str(moved)}):
            after = self.usage().analytics(window={"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(after, before)
        self.assertGreater(after["stats"]["totalMessages"], 0)

    def test_each_day_has_grok_s_own_figures_each_turn_once(self) -> None:
        payload = self.usage().sync_payload(since_date=None)
        day26, day27 = payload["2026-11-26"], payload["2026-11-27"]
        self.assertEqual((day26["total_input_tokens"], day26["total_output_tokens"],
                          day26["total_cache_read_tokens"], day26["total_cache_write_tokens"]), (300, 50, 600, 100))
        self.assertEqual(day26["total_cost"], 2.5)
        self.assertEqual((day27["total_input_tokens"], day27["total_output_tokens"],
                          day27["total_cache_read_tokens"]), (100, 10, 400))
        self.assertEqual(day27["total_cost"], 0.0)
        self.assertEqual((day26["total_messages"], day27["total_messages"]), (2, 3))
        self.assertEqual(payload["__session_dates__"], {"2026-11-26": 1, "2026-11-27": 2})
        [model] = day26["model_usage"]
        self.assertEqual((model["provider"], model["model"]), ("xai", "grok-4"))

    def test_the_sub_agents_session_is_not_listed(self) -> None:
        self.assertEqual(sorted(Path(p).parent.name for p in grok_usage.discover()), ["s1", "s2"])
        self.assertEqual(self.usage().list_sessions()["count"], 2)

    def test_the_dashboard_carries_the_reported_cost_and_says_what_is_unknown(self) -> None:
        usage = self.usage()
        with frozen_today("2026-11-27T12:00:00"):
            stats = usage.dashboard(window={"days": 30, "tz": "utc"})
            week = usage.dashboard(window={"days": 7, "tz": "utc"})
        tokens = stats["total_tokens"]
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache_read"], tokens["cache_write"]),
                         (400, 60, 1000, 100))
        self.assertEqual(stats["total_cost"], 2.5)
        self.assertEqual(stats["unpriced_messages"], 1)
        self.assertNotIn("unreported_calls", stats)
        daily = {row["date"]: (row["tokens"], row["cost"]) for row in stats["daily"] if row["messages"]}
        self.assertEqual(daily, {"2026-11-26": (350, 2.5), "2026-11-27": (110, 0.0)})
        self.assertEqual(week["total_tokens"], stats["total_tokens"])
        self.assertEqual(stats["by_model"][0]["total_cost"], 2.5)

    def test_session_telemetry_carries_real_figures_and_null_for_the_unknown(self) -> None:
        self.session("s4", "2026-11-27T10:00:00+00:00", turns=None, updates=[
            _update("2026-11-27T10:00:00", "user_message_chunk", content={"text": "secret"})])
        self.usage()
        payload = contribution(self.service.store, self.runtime)
        rows = {row["id"]: row for row in payload["sessions"]}
        self.assertEqual(sorted(rows), ["s1", "s2", "s4"])
        s1, s2, s4 = rows["s1"], rows["s2"], rows["s4"]
        self.assertEqual((s1["fresh"], s1["output"], s1["cache_read"], s1["cache_write"], s1["tokens"]),
                         (300, 50, 600, 100, 1050))
        self.assertEqual((s1["cost"], s1["cost_known"], s1["turns"]), (2.5, True, 1))     # turns: model calls
        self.assertEqual((s2["tokens"], s2["cost"], s2["cost_known"]), (510, None, False))
        self.assertEqual((s4["tokens"], s4["fresh"], s4["tokens_known"]), (None, None, False))
        totals = payload["totals"]
        self.assertEqual((totals["tokens"], totals["tokens_complete"]), (1560, False))
        self.assertEqual((totals["cost_usd"], totals["cost_complete"]), (2.5, False))
        self.assertNotIn("secret", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
