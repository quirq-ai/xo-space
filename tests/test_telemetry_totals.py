"""Stored projections commit atomically with facts and survive upgrades."""
import tempfile
import subprocess
import sys
from datetime import datetime, timezone
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.telemetry.records import Call, Prompt, Tool, ToolResult
from services.telemetry.store import Store


class TotalsTests(unittest.TestCase):
    def test_only_ingestion_and_import_read_raw_records(self):
        import ast
        import re
        root = Path(__file__).resolve().parents[1] / "services" / "telemetry"
        for path in root.glob("*.py"):
            if path.name in {"store.py", "argus_import.py"}:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(re.search(r"\b(?:from|join)\s+(?:calls|prompts|tools)\b", node.value, re.I),
                                      f"{path.name}:{node.lineno} reads raw records")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "telemetry.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)

    def test_totals_query_on_the_thread_that_uses_them(self):
        import threading
        from services.telemetry.query import Totals
        from services.telemetry.runtimes import Runtime
        totals = Totals(self.store, [Runtime("test", None, "lines", "Test", "test", "unavailable")])
        seen = []
        other = threading.Thread(target=lambda: seen.append((totals.db, self.store.reader())))
        other.start()
        other.join()
        self.assertIs(seen[0][0], seen[0][1])  # a sync dependency and its endpoint run on different threads
        self.assertIsNot(seen[0][0], totals.db)

    def write(self, records, file=1, forget=False):
        s = self.store
        s.db.execute("begin immediate")
        if forget:
            s.forget_file(file, "test")
        s.write("test", file, records)
        s.commit()

    def totals(self):
        return self.store.db.execute(
            "select sum(prompts),sum(calls),sum(fresh),sum(output),sum(cache_read),sum(cache_write) "
            "from day_usage where zone=0").fetchone()

    def test_growth_stream_copy_rewrite_and_late_error(self):
        self.assertTrue(hasattr(self.store, "commit"), "facts and totals need one commit boundary")
        at = "2026-12-01T23:59:59Z"
        call = Call("a", at, "model", 10, 2, 3, 4, id="reply")
        self.write([Prompt("a", "2026-12-01T23:59:58Z", id="ask"), call,
                    Tool("a", "tool", at, "read", call="reply")])
        self.assertEqual(self.totals(), (1, 1, 10, 2, 3, 4))
        self.write([Call("a", at, "model", 10, 8, 3, 4, id="reply"), ToolResult("a", "tool", True)])
        self.assertEqual(self.totals(), (1, 1, 10, 8, 3, 4))
        self.assertEqual(self.store.db.execute("select sum(errors) from day_tools where zone=0").fetchone()[0], 1)
        self.write([Call("b", at, "model", 10, 8, 3, 4, id="reply", origin="a")], file=2)
        self.assertEqual(self.totals(), (1, 1, 10, 8, 3, 4))
        self.write([], forget=True)
        self.assertEqual(self.totals(), (0, 1, 10, 8, 3, 4))
        self.write([Call("b", at, "model", 5, 1, id="new")], file=2, forget=True)
        self.assertEqual(self.totals(), (0, 1, 5, 1, 0, 0))
        self.assertEqual(self.store.check_totals(), [])

    def test_failed_commit_rolls_back_facts_and_totals(self):
        self.assertTrue(hasattr(self.store, "commit"))
        self.write([Call("a", "2026-12-01T00:00:00Z", "m", 1, 2, id="one")])
        self.store.db.execute("begin immediate")
        self.store.write("test", 1, [Call("a", "2026-12-02T00:00:00Z", "m", 3, 4, id="two")])
        with patch.object(self.store, "derive", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.store.commit()
        self.store.rollback()
        self.assertEqual(self.totals(), (0, 1, 1, 2, 0, 0))
        self.assertEqual(self.store.db.execute("select count(*) from calls").fetchone()[0], 1)

    def test_upgrade_zone_change_and_repair_preserve_facts(self):
        self.assertTrue(hasattr(self.store, "commit"))
        self.write([Call("a", "2026-12-01T23:59:59Z", "m", 1, 2, id="one")])
        self.store.db.execute("delete from meta where key='derived'")
        self.store.db.execute("delete from day_usage")
        with patch.object(Store, "zones", return_value=[0, 22]):
            self.store.refresh_totals()
            days = self.store.db.execute("select zone,day from day_usage order by zone").fetchall()
            self.assertEqual(days[1][1], days[0][1] + 1)
            self.store.db.execute("update day_usage set output=999 where zone=0")
            self.assertEqual(len(self.store.check_totals()), 1)
            self.assertEqual(self.store.check_totals(), [])
        self.assertEqual(self.totals(), (0, 1, 1, 2, 0, 0))
        self.assertEqual(self.store.db.execute("select output from calls").fetchone()[0], 2)

    def test_process_exit_during_upgrade_leaves_rebuild_retryable(self):
        self.write([Call("a", "2026-12-01T00:00:00Z", "m", 1, 2, id="one")])
        self.store.db.execute("delete from meta where key='derived'")
        for table in ("day_usage", "day_tools", "replies", "session_files"):
            self.store.db.execute(f"drop table {table}")
        code = """
import os, sys
from services.telemetry.store import Store
derive = Store.derive
def interrupted(self, sessions):
    derive(self, sessions)
    os._exit(17)
Store.derive = interrupted
Store(sys.argv[1])
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.path)], check=False)
        self.assertEqual(result.returncode, 17)
        reopened = Store(self.path)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.db.execute("select sum(output) from day_usage where zone=0").fetchone()[0], 2)
        self.assertEqual(reopened.check_totals(), [])

    def test_upgrade_drops_only_obsolete_totals(self):
        self.write([Call("a", "2026-12-01T00:00:00Z", "m", 1, 2, id="one")])
        for name in ("daily", "daily_tools", "revisions"):
            self.store.db.execute(f"create table {name}(obsolete integer)")
        self.store.set_meta("derived", "old")
        self.store.refresh_totals()
        tables = {r[0] for r in self.store.db.execute("select name from sqlite_master where type='table'")}
        self.assertFalse(tables & {"daily", "daily_tools", "revisions"})
        self.assertEqual(self.totals(), (0, 1, 1, 2, 0, 0))

    def test_price_edit_rebuilds_totals_in_same_commit(self):
        self.store.db.execute("insert into files(id,path,runtime,stamp) values(1,'test','test','test')")
        self.write([Call("a", "2026-12-01T00:00:00Z", "m", 1, 2, id="one")])
        pricing = SimpleNamespace(revision="first")
        runtime = SimpleNamespace(name="test", cost="estimated", module=SimpleNamespace(PRICING=pricing),
                                  price=lambda call: 0.25)
        self.store.price_missing(runtime)
        self.assertEqual(self.store.db.execute("select cost from day_usage where zone=0").fetchone()[0], 0.25)
        pricing.revision = "edited"
        runtime.price = lambda call: None
        self.store.price_missing(runtime)
        self.assertEqual(self.store.db.execute("select cost,priced from day_usage where zone=0").fetchone(), (None, 0))
        self.assertEqual(self.totals(), (0, 1, 1, 2, 0, 0))

    def test_check_ignores_float_summation_order_but_repairs_changed_cost(self):
        self.write([Call("a", "2026-12-01T00:00:00Z", "m", 1, 2, id="one", cost=0.7293955)])
        self.store.db.execute("update day_usage set cost=0.7293955000000001")
        self.assertEqual(self.store.check_totals(), [])
        self.store.db.execute("update day_usage set cost=1.0")
        self.assertEqual(len(self.store.check_totals()), 1)

    def test_views_read_projections_and_pool_reply_times(self):
        from services import telemetry
        self.assertTrue(hasattr(telemetry, "Totals"), "pages must read stored projections")
        from services.telemetry.query import Totals
        from services.telemetry.runtimes import Runtime
        today = datetime.now(timezone.utc).date().isoformat()
        self.write([Prompt("a", today + "T00:00:00Z", id="p1"),
                    Call("a", today + "T00:00:01Z", "m", 1, 2, 3, 4, id="one"),
                    Prompt("b", today + "T00:00:00Z", id="p2"),
                    Call("b", today + "T00:00:05Z", "m", 2, 3, 4, 5, id="two")])
        totals = Totals(self.store, [Runtime("test", None, "lines", "Test", "test", "unavailable")])
        window = {"days": 3, "tz": "utc"}
        def no_raw(action, table, column, *_):
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table in {"calls", "prompts", "tools"} else sqlite3.SQLITE_OK
        import sqlite3
        totals.db.set_authorizer(no_raw)
        self.addCleanup(totals.db.close)
        card = totals.summary_card(window=window)
        self.assertEqual(card["totalTokens"], 24)
        self.assertEqual(sum(card["tokenBreakdown"].values()), 24)
        self.assertEqual(totals.list_sessions()["count"], 2)
        analytics = totals.analytics(window=window)
        self.assertEqual(analytics["stats"]["avgLatencyMs"], 3000)
        self.assertEqual([r["date"] for r in analytics["performance"]], [today])

    def test_native_tokens_make_only_their_dated_breakdown_unknown(self):
        from services.telemetry.combine import add_card
        zero = dict(input=0, output=0, cacheRead=0, cacheWrite=0)
        a = {"totalTokens": 0, "totalCost": 0, "totalMessages": 0, "tokenBreakdown": zero,
             "dailyCost": [{"date": day, "tokens": 0, "cost": 0, "messages": 0, "tokenBreakdown": zero}
                           for day in ("2026-12-01", "2026-12-02")]}
        b = {"totalTokens": 9, "totalCost": 0, "totalMessages": 1,
             "dailyCost": [{"date": "2026-12-02", "tokens": 9, "cost": 0, "messages": 1}]}
        result = add_card(a, b)
        self.assertEqual(result["totalTokens"], 9)
        self.assertIsNone(result["tokenBreakdown"])
        self.assertEqual(result["dailyCost"][0]["tokenBreakdown"], zero)
        self.assertIsNone(result["dailyCost"][1]["tokenBreakdown"])
        self.assertEqual(a["tokenBreakdown"], zero)

    def test_projection_views_after_streaming_growth_and_removal(self):
        from services.telemetry.query import Totals
        from services.telemetry.runtimes import Runtime
        today = datetime.now(timezone.utc).date().isoformat()
        runtime = Runtime("test", None, "lines", "Test", "", "unavailable")
        rows = [Prompt("a", today + "T01:00:00Z", id="p"),
                Call("a", today + "T01:00:02Z", "m", 5, 6, 7, 8, id="reply", cost=0.5),
                Tool("a", "t", today + "T01:00:02Z", "read", call="reply")]
        for records, tokens, cost in ((rows, 26, 0.5),
                (rows + [Call("a", today + "T01:00:02Z", "m", 5, 9, 7, 8, id="reply", cost=0.6)], 29, 0.6),
                ([], 0, 0)):
            self.write(records, forget=True)
            views = Totals(self.store, [runtime])
            window = {"days": 3, "tz": "utc"}
            card, analytics = views.summary_card(window=window), views.analytics(window=window)
            self.assertEqual((card["totalTokens"], card["totalCost"]), (tokens, cost))
            self.assertEqual((analytics["stats"]["totalTokens"], analytics["stats"]["totalCost"]), (tokens, cost))
            self.assertEqual(analytics["toolUsage"]["totalCalls"], 1 if records else 0)
            self.assertEqual(sum(s["totalTokens"] for s in views.list_sessions()["sessions"]), tokens)
            if records:
                summary = views.summary(window=window)
                self.assertEqual((summary["input"], summary["cacheRead"], summary["cacheWrite"]), (5, 7, 8))
                self.assertEqual(summary["latency"]["avgMs"], 2000)
        self.addCleanup(self.store.reader().close)

    def test_tool_days_preserve_sessions_and_analytics_contracts(self):
        with patch.object(Store, "zones", return_value=[0, 22]):
            self.store.refresh_totals()
            self.write([Call("a", "2026-12-01T23:59:59Z", "m", 1, 1, id="utc"),
                        Tool("a", "u", "2026-12-02T00:00:01Z", "utc", call="utc"),
                        Call("a", "2026-12-01T18:29:59Z", "m", 1, 1, id="local"),
                        Tool("a", "l", "2026-12-01T18:30:01Z", "local", call="local"),
                        Tool("a", "o", "2026-12-02T01:00:00Z", "orphan")])
            for zone, name in ((0, "utc"), (22, "local")):
                day, observed = self.store.db.execute(
                    "select day,observed_day from day_tools where zone=? and name=?", (zone, name)).fetchone()
                self.assertEqual(observed, day + 1)
                self.assertEqual(self.store.db.execute(
                    "select sum(calls) from day_tools where zone=? and linked=1", (zone,)).fetchone()[0], 2)
                self.assertEqual(self.store.db.execute(
                    "select sum(calls) from day_tools where zone=?", (zone,)).fetchone()[0], 3)

    def test_watcher_keeps_augmented_rows_for_usage(self):
        from services.cowork_agent.visualizer.workspace import sessionslist
        row = {"nativeSessionId": "s", "backend": "test"}
        saved = {"sessions": {"key": {"messageCount": 4, "usage": {"input_tokens": 7}, "lastActivity": 1700000000000}}}
        scope = SimpleNamespace(saved_session_counts=lambda: saved)
        with patch.object(sessionslist.session_index, "read_session_index", return_value={"key": row}), \
                patch.object(sessionslist.scopes, "resolve_scope", return_value=scope):
            kept = sessionslist._collect(["project"])["project"]["key"]
        self.assertEqual((kept["messageCount"], kept["usage"], kept["lastActivity"]),
                         (4, {"input_tokens": 7}, 1700000000000))
        self.assertEqual(kept["_project_id"], "project")

    def test_tool_on_uncounted_copy_is_counted_once_for_original(self):
        at = "2026-12-01T00:00:00Z"
        self.write([Call("a", at, "m", 1, 1, id="shared")])
        self.write([Call("b", at, "m", 1, 1, id="shared", origin="a"),
                    Tool("b", "t", at, "read", call="shared")], file=2)
        rows = self.store.db.execute("select s.native,sum(t.calls) from day_tools t join sessions s on s.id=t.session where zone=0 group by s.native").fetchall()
        self.assertEqual(rows, [("a", 1)])
        self.write([Tool("a", "t", at, "read", call="shared")])
        self.assertEqual(self.store.db.execute("select sum(calls) from day_tools where zone=0").fetchone()[0], 1)
        self.write([], file=1, forget=True)
        self.assertEqual(self.store.db.execute("select s.native,sum(t.calls) from day_tools t join sessions s on s.id=t.session where zone=0 group by s.native").fetchall(), [("b", 1)])

    def test_codex_tool_replayed_in_subagent_counts_once(self):
        import json
        from services.cowork_agent.adapters.codex.usage.reader import read_lines
        at = "2026-12-01T00:00:00Z"
        for fid, meta in ((1, {"id": "root"}), (2, {"id": "child", "session_id": "root"})):
            rows = [{"type": "session_meta", "payload": meta},
                    {"type": "response_item", "timestamp": at,
                     "payload": {"type": "function_call", "call_id": "tool", "name": "read_file"}},
                    {"type": "token_usage_record", "timestamp": at,
                     "payload": {"response_id": "reply", "usage": {"input_tokens": 10, "output_tokens": 2}}}]
            records = list(read_lines(f"rollout-{fid}.jsonl", [json.dumps(r).encode() for r in rows], {}))
            self.store.db.execute("begin immediate")
            self.store.write("codex", fid, records)
            self.store.commit()
        self.assertEqual(self.store.db.execute("select sum(calls) from day_tools where zone=0").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("select count(*) from tools").fetchone()[0], 2)
