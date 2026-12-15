"""The usage service (``services/telemetry``) over transcripts shaped as Claude Code
and Codex wrote them on 11-27: what counts once (streamed parts, copies in other
files, forks, sub-agents), which day it lands on, and that only changed files are
read again. Each test reads its own folder into its own telemetry.db."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from services.telemetry import Service, Usage, argus_import, runtime
from services.telemetry.sessions_view import contribution

DAY = {"days": 1, "tz": "utc"}


def _at(days_ago: int, hour: int, minute: int = 0, second: int = 0) -> str:
    """A UTC stamp ``days_ago`` days before today (UTC), as the CLIs write it."""
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return (day + timedelta(hours=hour, minutes=minute, seconds=second)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _write(path: Path, records: list[dict]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(path)


def _user(ts: str, content) -> dict:
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}}


def _reply(ts: str, msg_id: str, inp: int, out: int, *, model: str = "claude-opus-5-5", cache_r: int = 0) -> dict:
    return {"type": "assistant", "timestamp": ts, "message": {
        "id": msg_id, "model": model, "role": "assistant",
        "usage": {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cache_r,
                  "cache_creation_input_tokens": 0}}}


class _ServiceTest(unittest.TestCase):
    RUNTIMES = ("claude_code", "codex")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        patch = mock.patch.dict(os.environ, {"CLAUDE_PROJECTS_DIR": str(self.claude),
                                             "CODEX_HOME": str(self.codex)})
        patch.start()
        self.addCleanup(patch.stop)
        self.service = Service(self.root / "telemetry.db")
        self.runtimes = [runtime(name) for name in self.RUNTIMES]

    def usage(self) -> Usage:
        self.service.reader.refresh(self.runtimes)
        return Usage(self.service.store, self.runtimes)

    def dashboard(self, days: int = 1) -> dict:
        return self.usage().dashboard(window={"days": days, "tz": "utc"})


class ClaudeTests(_ServiceTest):
    def test_polling_views_share_ingestion_and_a_failed_collection_holds_sync(self) -> None:
        from services import telemetry

        adapter = self.runtimes[0].module
        path = self.claude / "p" / "s1.jsonl"
        records = [_reply(_at(0, 8), "first", 8, 2)]
        _write(path, records)
        with mock.patch.object(telemetry, "service", return_value=self.service), \
                mock.patch.object(telemetry, "runtimes", return_value=self.runtimes), \
                mock.patch.dict(os.environ, {"ARGUS_DB": str(self.root / "absent")}), \
                mock.patch.object(adapter, "discover", wraps=adapter.discover) as discover:
            for _ in range(5):
                card = telemetry.usage().summary_card(window=DAY)
                self.assertEqual(card["totalTokens"], 10)
                telemetry.sessions()
            self.assertEqual(discover.call_count, 1)
            _write(path, records + [_reply(_at(0, 9), "next", 12, 3)])
            discover.side_effect = OSError("unavailable")
            self.service.refresh()
            self.assertTrue(self.service.sync_payload()["__incomplete__"])
            discover.side_effect = None
            self.service.refresh()
            self.assertEqual(telemetry.usage().summary_card(window=DAY)["totalTokens"], 25)
            self.assertTrue(self.service.sync_payload())

    def sub_agent(self, records: list[dict]) -> str:
        for r in records:
            r.update(isSidechain=True, sessionId="s1")
        return _write(self.claude / "p" / "s1" / "subagents" / "agent-a1.jsonl", records)

    def test_a_message_streamed_in_parts_counts_once(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [
            _user(_at(0, 9), "hello"),
            _reply(_at(0, 9, 0, 5), "m1", 100, 10, cache_r=50),
            _reply(_at(0, 9, 0, 6), "m1", 100, 10, cache_r=50),        # the same message, another part
            _user(_at(0, 9, 1), [{"type": "tool_result", "content": "ok"}]),
            _reply(_at(0, 9, 1, 3), "m2", 200, 20),
        ])
        d = self.dashboard()
        self.assertEqual(d["total_tokens"], {"input": 300, "output": 30, "reasoning": 0, "cache_read": 50,
                                             "cache_write": 0})
        self.assertEqual(d["total_sessions"], 1)
        self.assertEqual(d["daily"][-1]["total_tokens"], d["total_tokens"])

    def test_a_call_first_seen_before_midnight_lands_on_that_day_once(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [
            _reply(_at(1, 23, 59, 59), "m1", 7, 1),
            _reply(_at(0, 0, 0, 0), "m1", 7, 1),                    # its next part, after midnight
        ])
        self.assertEqual([row["total_tokens"]["input"] for row in self.dashboard(2)["daily"]], [7, 0])

    def test_a_sub_agents_calls_count_in_its_session_and_a_copied_call_once(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [_user(_at(0, 9), "go"), _reply(_at(0, 9, 0, 2), "m1", 100, 10)])
        self.sub_agent([_user(_at(0, 9, 1), "look into it"),
                        _reply(_at(0, 9, 0, 2), "m1", 100, 10),              # the parent's call, copied
                        _reply(_at(0, 9, 1, 5), "m2", 40, 4)])
        usage = self.usage()
        d = usage.dashboard(window=DAY)
        self.assertEqual((d["total_tokens"]["input"], d["total_tokens"]["output"]), (140, 14))
        self.assertEqual(d["total_sessions"], 1)
        self.assertEqual([(s["session_id"], s["total_tokens"]) for s in d["by_session"]], [("s1", 154)])
        self.assertEqual(usage.summary(window=DAY)["totalTokens"], 154)
        self.assertEqual(usage.summary_card(window=DAY)["totalTokens"], 154)
        self.assertEqual([r["sessionId"] for r in usage.list_sessions()["sessions"]], ["s1"])
        self.assertEqual(usage.get_session("s1")["totalTokens"], 154)

    def test_a_session_copied_into_another_folder_counts_once(self) -> None:
        sent = {**_user(_at(0, 9), "go"), "uuid": "u1", "sessionId": "s1"}
        call = {**_reply(_at(0, 9, 0, 2), "m1", 100, 10), "sessionId": "s1"}
        _write(self.claude / "p" / "s1.jsonl", [sent, call])
        _write(self.claude / "q" / "s1.jsonl", [sent, call])
        usage = self.usage()
        self.assertEqual(usage.summary(window=DAY)["messageCounts"]["user"], 1)
        self.assertEqual(usage.summary(window=DAY)["totalTokens"], 110)

    def test_only_messages_sent_to_the_session_count_and_an_error_record_is_no_call(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [
            _user(_at(0, 9), "<relay from=\"owner\">please</relay>"),
            {**_user(_at(0, 9, 0, 1), "[Image: a.png]"), "isMeta": True},
            _user(_at(0, 9, 0, 2), "[Request interrupted by user]"),
            _user(_at(0, 9, 0, 3), [{"type": "text", "text": "<task-notification>done</task-notification>"}]),
            {**_user(_at(0, 9, 0, 4), "This session is being continued"), "isCompactSummary": True},
            {"type": "assistant", "timestamp": _at(0, 9, 0, 5), "message": {
                "id": "e1", "model": "<synthetic>", "usage": {"input_tokens": 0, "output_tokens": 0}}},
            _reply(_at(0, 9, 0, 6), "m1", 5, 1),
        ])
        usage = self.usage()
        self.assertEqual([m["model_id"] for m in usage.dashboard(window=DAY)["by_model"]], ["claude-opus-5-5"])
        self.assertEqual(usage.summary(window=DAY)["messageCounts"]["user"], 1)

    def test_days_are_calendar_days_in_the_windows_zone(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [_reply(_at(0, 0, 0, 0), "m1", 5, 1)])   # 05:30 in India, today
        d = self.usage().dashboard(window={"days": 2, "tz": "Asia/Kolkata"})
        india = timezone(timedelta(hours=5, minutes=30))
        local_day = (datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                     .astimezone(india).date().isoformat())
        self.assertEqual({r["date"]: r["tokens"] for r in d["daily"] if r["tokens"]}, {local_day: 6})

    def test_only_a_changed_file_is_read_again_and_a_deleted_ones_usage_is_kept(self) -> None:
        one = _write(self.claude / "p" / "s1.jsonl", [_user(_at(0, 9), "go"), _reply(_at(0, 9, 0, 1), "m1", 5, 1)])
        two = _write(self.claude / "p" / "s2.jsonl", [_user(_at(0, 9), "go"), _reply(_at(0, 9, 0, 1), "m9", 1, 1)])
        self.dashboard()
        module = self.runtimes[0].module
        with mock.patch.object(module, "read_lines", wraps=module.read_lines) as read:
            self.assertEqual(self.dashboard()["total_tokens"]["input"], 6)
            self.assertEqual(read.call_count, 0)                     # nothing changed: nothing read
            with open(one, "a") as stream:
                stream.write(json.dumps(_reply(_at(0, 9, 0, 9), "m2", 6, 1)) + "\n")
            self.assertEqual(self.dashboard()["total_tokens"]["input"], 12)
            self.assertEqual({c.args[0] for c in read.call_args_list}, {one})
        os.unlink(two)                      # Claude Code deletes old transcripts; their usage stays
        self.assertEqual(self.dashboard()["total_tokens"]["input"], 12)


class CodexTests(_ServiceTest):
    def rollout(self, uuid: str, session_id: str, records: list[dict], *, archived: bool = False) -> str:
        meta = {"type": "session_meta", "timestamp": _at(0, 9), "payload": {"id": uuid, "session_id": session_id}}
        folder = self.codex / "archived_sessions" if archived else self.codex / "sessions" / "2026" / "11" / "27"
        return _write(folder / f"rollout-2026-11-27T09-00-00-{uuid}.jsonl", [meta, *records])

    @staticmethod
    def user(ts: str, text: str) -> dict:
        return {"type": "event_msg", "timestamp": ts, "payload": {"type": "user_message", "message": text}}

    @staticmethod
    def call(ts: str, response: str, inp: int, cached: int, out: int) -> dict:
        return {"type": "token_usage_record", "timestamp": ts, "payload": {
            "turn_id": "t1", "response_id": response, "usage": {
                "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}}}

    @staticmethod
    def count(ts: str, inp: int, cached: int, out: int, total: int) -> dict:
        usage = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out}
        return {"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count", "info": {
            "last_token_usage": usage, "total_token_usage": {**usage, "total_tokens": total}}}}

    def tokens(self) -> tuple[int, int, int]:
        t = self.dashboard()["total_tokens"]
        return t["input"], t["cache_read"], t["output"]

    def test_each_response_counts_once_and_token_counts_are_not_added_again(self) -> None:
        root = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
        self.rollout(root, root, [
            {"type": "turn_context", "timestamp": _at(0, 9), "payload": {"turn_id": "t1", "model": "gpt-6.2-sol"}},
            self.user(_at(0, 9, 0, 1), "fix the build"),
            self.call(_at(0, 9, 0, 3), "resp_1", 1000, 600, 50),
            self.count(_at(0, 9, 0, 3), 1000, 600, 50, 1050),
            self.count(_at(0, 9, 0, 4), 1000, 600, 50, 1050),                  # repeated with a limits update
            self.call(_at(0, 9, 0, 9), "resp_2", 300, 0, 20),                   # a compaction call
        ])
        self.assertEqual(self.tokens(), (700, 600, 70))
        self.assertEqual([m["model_id"] for m in self.dashboard()["by_model"]], ["gpt-6.2-sol"])

    def test_without_per_response_records_a_repeated_count_and_a_context_reset_are_skipped(self) -> None:
        root = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0002"
        self.rollout(root, root, [
            self.count(_at(0, 9, 0, 3), 1000, 600, 50, 1050),
            self.count(_at(0, 9, 0, 4), 1000, 600, 50, 1050),
            self.count(_at(0, 9, 0, 5), 0, 0, 0, 1050),                       # the context after compaction
            self.count(_at(0, 9, 0, 9), 200, 100, 5, 1255),
        ])
        self.assertEqual(self.tokens(), (500, 700, 55))

    def test_a_rollout_resumed_on_a_codex_that_writes_records_keeps_its_earlier_counts(self) -> None:
        root = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0007"
        self.rollout(root, root, [
            self.count(_at(0, 9, 0, 3), 1000, 600, 50, 1050),                 # an older codex: counts only
            self.call(_at(0, 9, 5, 0), "resp_1", 300, 100, 20),
            self.count(_at(0, 9, 5, 0), 300, 100, 20, 1370),                  # repeats the record before it
        ])
        self.assertEqual(self.tokens(), (600, 700, 70))

    def test_a_forks_copy_of_its_parents_turns_counts_once_in_the_parent(self) -> None:
        root, fork = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0005", "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0006"
        history = [self.user(_at(0, 9), "plan it"), self.count(_at(0, 9, 0, 2), 100, 0, 10, 110)]
        self.rollout(root, root, history)
        self.rollout(fork, root, [*history, self.count(_at(0, 9, 1, 2), 50, 0, 5, 165)])
        usage = self.usage()
        self.assertEqual(self.tokens(), (150, 0, 15))
        self.assertEqual(usage.summary(window=DAY)["messageCounts"]["user"], 1)

    def test_a_sub_agents_rollout_counts_in_its_root_session(self) -> None:
        root, child = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0003", "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0004"
        self.rollout(root, root, [self.user(_at(0, 9), "plan it"), self.call(_at(0, 9, 0, 2), "r1", 100, 0, 10)])
        self.rollout(child, root, [self.user(_at(0, 9, 1), "sub-task"), self.call(_at(0, 9, 1, 2), "r2", 50, 0, 5)])
        usage = self.usage()
        d = usage.dashboard(window=DAY)
        self.assertEqual(d["total_sessions"], 1)
        self.assertEqual([(s["session_id"], s["total_tokens"]) for s in d["by_session"]], [(root, 165)])
        self.assertEqual([r["sessionId"] for r in usage.list_sessions()["sessions"]], [root])
        self.assertEqual(usage.get_session(root)["totalTokens"], 165)

    def test_archived_rollouts_count(self) -> None:
        uuid = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff000a"
        self.rollout(uuid, uuid, [self.call(_at(0, 9), "r1", 10, 0, 1)], archived=True)
        self.assertEqual(self.tokens(), (10, 0, 1))


class ArgusImportTests(_ServiceTest):
    """The switch-over: Argus's history of transcripts the CLI deleted, imported once."""
    RUNTIMES = ("claude_code",)

    def argus_db(self, path: Path, sessions: dict) -> Path:
        db = sqlite3.connect(path)
        db.executescript(
            "create table sessions(id text primary key, agent text, project_path text, agent_version text);"
            "create table turns(id text primary key, session_id text, sequence int, timestamp text, model text,"
            " fresh_input_tokens int, output_tokens int, cache_read_tokens int, cache_write_tokens int,"
            " cache_write_5m_tokens int, cache_write_1h_tokens int, cost_usd real);"
            "create table tool_calls(id text primary key, session_id text, turn_index int, tool_name text,"
            " is_error int, input_size int, subagent_type text, timestamp text);")
        for sid, turns in sessions.items():
            db.execute("insert into sessions values(?,?,?,?)", (f"claude_code:{sid}", "claude_code", "/p", "2.1"))
            for seq, (mid, fresh, out, cost) in enumerate(turns):
                db.execute("insert into turns values(?,?,?,?,?,?,?,0,0,null,null,?)",
                           (f"claude_code:{sid}:{mid}", f"claude_code:{sid}", seq, _at(0, 10, seq), "claude-opus-5-5",
                            fresh, out, cost))
            db.execute("insert into tool_calls values(?,?,0,'Read',1,10,null,?)",
                       (f"claude_code:{sid}:t1", f"claude_code:{sid}", _at(0, 10)))
        db.commit()
        db.close()
        return path

    def test_a_deleted_transcripts_history_is_imported_once_and_a_read_one_is_not_doubled(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [_user(_at(0, 9), "hi"), _reply(_at(0, 9, 0, 5), "m1", 100, 10)])
        self.usage()
        db = self.argus_db(self.root / "argus.db", {
            "s1": [("m1", 100, 10, 0.5)],                                # read from its transcript already
            "gone": [("g1", 40, 4, 0.25), ("g2", 60, 6, 0.75), ("g3", 0, 0, 0.0)],   # g3: a CLI placeholder
        })
        self.assertEqual(argus_import.import_once(self.service.store, db), 1)
        self.assertEqual(argus_import.import_once(self.service.store, db), 0)      # done: never opened again
        d = self.dashboard()
        self.assertEqual((d["total_tokens"]["input"], d["total_tokens"]["output"], d["total_messages"]),
                         (200, 20, 4))    # 3 calls (the placeholder is none) + 1 sent message
        gone = next(s for s in contribution(self.service.store, self.runtimes[0])["sessions"] if s["id"] == "gone")
        self.assertEqual((gone["turns"], gone["tokens"], gone["cost"]), (2, 110, 1.0))   # Argus's own cost kept
        self.assertEqual(gone["tools"], [{"name": "Read", "calls": 1, "errors": 1}])

    def test_rebuild_restores_import_only_history_after_original_argus_is_gone(self) -> None:
        argus = self.argus_db(self.root / "original.db", {"gone": [("m", 40, 4, 0.25)]})
        self.assertEqual(argus_import.import_once(self.service.store, argus), 1)
        self.service.store.db.close()
        self.service.store.path.write_bytes(b"corrupt" * 100)
        argus.unlink()
        rebuilt = Service(self.service.store.path)
        self.assertEqual(argus_import.import_once(rebuilt.store, argus), 1)
        row = contribution(rebuilt.store, self.runtimes[0])["sessions"][0]
        self.assertEqual((row["id"], row["tokens"], row["cost"]), ("gone", 44, 0.25))

    def test_repaired_archive_is_retried_and_a_second_damaged_store_rebuilds(self) -> None:
        original = self.argus_db(self.root / "original.db", {"gone": [("g1", 1, 1, 0.1)]})
        self.assertEqual(argus_import.import_once(self.service.store, original), 1)
        original.unlink()
        archive = self.service.store.import_archive
        good = archive.read_bytes()
        self.service.store.db.close()
        path = self.service.store.path
        path.write_bytes(b"damaged" * 99)
        second = Service(path)
        second.store.db.close()
        second.store.path.write_bytes(b"also damaged" * 99)
        rebuilt = Service(path)
        archive.write_bytes(b"broken")
        self.assertEqual(argus_import.import_once(rebuilt.store, original), 0)
        self.assertIsNone(rebuilt.store.get_meta(argus_import.DONE))
        archive.write_bytes(good)
        self.assertEqual(argus_import.import_once(rebuilt.store, original), 1)

    def test_no_argus_or_a_broken_one_never_breaks_a_start(self) -> None:
        self.assertEqual(argus_import.import_once(self.service.store, self.root / "none.db"), 0)
        self.assertEqual(self.service.store.get_meta(argus_import.DONE), "no argus.db")
        other = Service(self.root / "other.db")
        broken = self.root / "broken.db"
        broken.write_bytes(b"not a database" * 100)
        with self.assertLogs(argus_import.logger, "WARNING"):
            self.assertEqual(argus_import.import_once(other.store, broken), 0)
        self.assertIsNone(other.store.get_meta(argus_import.DONE))                # tried again next start
        self.assertEqual(argus_import.import_once(other.store, self.argus_db(self.root / "a.db", {
            "gone": [("g1", 1, 1, 0.1)]})), 1)


class MergedTests(_ServiceTest):
    def test_estimated_adapter_requires_pricing_revision_before_collection(self) -> None:
        import importlib
        from types import SimpleNamespace
        providers = importlib.import_module("services.telemetry.runtimes")
        good = SimpleNamespace(READ="lines", discover=lambda: [], read_lines=lambda *args: [],
                               RUNTIME={"cost": "estimated"}, price=lambda call: None,
                               PRICING=SimpleNamespace(revision="v1"))
        for pricing in (None, SimpleNamespace(), SimpleNamespace(revision=12)):
            bad = SimpleNamespace(**{**vars(good), "PRICING": pricing})
            modules = {"bad_rates": bad, "good_rates": good}
            with mock.patch.object(providers, "list_capability_providers", return_value=list(modules)), \
                    mock.patch.object(providers, "try_load_capability", side_effect=lambda cap, agent: modules[agent]), \
                    mock.patch.object(providers, "_broken", {}):
                with self.assertLogs(providers.logger, level="WARNING") as logs:
                    found = providers._discover()
                self.assertEqual([rt.name for rt in found], ["good_rates"])
                self.assertIn("PRICING.revision", " ".join(logs.output))
                self.service.reader.refresh(found)
                for rt in found:
                    self.service.store.price_missing(rt)

    def test_two_runtimes_can_use_the_same_local_call_id(self) -> None:
        from services.telemetry.records import Call

        store = self.service.store
        store.db.execute("begin immediate")
        for rt in self.runtimes:
            fid = store.db.execute("insert into files(path,runtime,stamp) values(?,?,'')",
                                   (rt.name, rt.name)).lastrowid
            store.write(rt.name, fid, [Call("example", _at(0, 8), "model", 10, 2, id="1")])
        store.commit()
        both = Usage(store, self.runtimes)
        self.assertEqual(both.summary_card(window=DAY)["totalTokens"], 24)

    def test_damaged_store_is_preserved_and_rebuilt_at_a_stable_location(self) -> None:
        damaged = self.root / "damaged.db"
        damaged.write_bytes(b"bad data" * 100)
        first = Service(damaged)
        _write(self.claude / "p" / "one.jsonl", [_reply(_at(0, 9), "first", 10, 2)])
        first.reader.refresh(self.runtimes)
        reopened = Service(damaged)
        self.assertEqual(first.store.path, reopened.store.path)
        self.assertEqual(Usage(reopened.store, self.runtimes).summary_card(window=DAY)["totalTokens"], 12)
        self.assertEqual(damaged.read_bytes(), b"bad data" * 100)

    def test_project_answer_survives_an_unrelated_session_change(self) -> None:
        from services.cowork_agent.adapters import usage_common
        _write(self.claude / "p" / "one.jsonl", [_reply(_at(0, 9), "first", 10, 2)])
        self.service.reader.refresh(self.runtimes)
        selected = Usage(self.service.store, self.runtimes, {("claude_code", "one")})
        with mock.patch.object(usage_common, "summary_card", side_effect=AssertionError("recounted calls")):
            self.assertEqual(selected.summary_card(window=DAY)["totalTokens"], 12)
            _write(self.claude / "p" / "two.jsonl", [_reply(_at(0, 10), "second", 2, 2)])
            self.service.reader.refresh(self.runtimes)
            self.assertEqual(selected.summary_card(window=DAY)["totalTokens"], 12)

    def test_native_project_reads_only_observed_events_and_reuses_a_repeat(self) -> None:
        from services.cowork_agent.adapters.openclaw.usage import project_usage as adapter

        rows = {"openclaw:main:web:s": {"nativeSessionId": "s", "_project_id": "app"}}
        path = self.root / "main" / "sessions" / "s.jsonl"
        def reply(at, tokens):
            return {"type": "message", "timestamp": at,
                    "message": {"role": "assistant", "model": "m",
                                "usage": {"input": tokens, "output": 2}}}
        first = reply(_at(0, 8), 12)
        _write(path, [first])
        observed_end = path.stat().st_size
        _write(path, [first, reply(_at(0, 9), 25)])
        from services import telemetry
        from services.cowork_agent.visualizer.ingest.jsonl_tail import OffsetStore
        offsets = OffsetStore(self.root / "offsets.json")
        offsets.set(path, offset=observed_end, inode=path.stat().st_ino)
        with mock.patch.object(telemetry, "service", return_value=self.service), \
                mock.patch.object(adapter, "_OPENCLAW_AGENTS_DIR", self.root), \
                mock.patch.object(adapter.jsonl_tail, "OffsetStore", return_value=offsets):
            source = adapter.Source(offsets)
            def tokens():
                return dict(adapter.observed(rows))["s"][1]["tokens"]
            self.assertEqual(tokens(), {"input": 12, "output": 2})
            with mock.patch.object(adapter.Source, "groups_from_lines", side_effect=AssertionError("replay")):
                self.assertEqual(tokens(), {"input": 12, "output": 2})
            list(source._tail_one("app", path))
            self.assertEqual(tokens(), {"input": 37, "output": 4})
            writes = self.service.store.db.total_changes
            self.assertEqual(list(source._tail_one("app", path)), [])
            self.assertEqual(self.service.store.db.total_changes, writes)
            archived = path.with_suffix(".jsonl.reset.1")
            path.rename(archived)
            self.service = Service(self.root / "telemetry.db")
            telemetry.service.return_value = self.service
            self.assertEqual(tokens(), {"input": 37, "output": 4})
            path.write_bytes(archived.read_bytes())
            self.assertEqual(list(source._tail_one("app", path)), [])
            self.assertEqual(tokens(), {"input": 37, "output": 4})

    def test_collector_adopts_archive_before_first_page_and_retries_unreadable_log(self) -> None:
        from services import telemetry
        from services.cowork_agent.adapters.openclaw import visualizer_source as adapter
        from services.cowork_agent.visualizer import watcher
        from services.cowork_agent.visualizer.ingest.jsonl_tail import OffsetStore
        from services.doctor import liveness

        offsets = OffsetStore(self.root / "offsets.json")
        source = adapter.Source(offsets)
        names = ["archived", "blocked", "last"]
        paths = [self.root / "main" / "sessions" / f"{n}.jsonl" for n in names]
        for path, value in zip(paths, (105, 100, 7)):
            _write(path, [{"type": "message", "timestamp": _at(0, 8),
                           "message": {"role": "assistant", "usage": {"input": value}}}])
        archived, blocked, _ = paths
        offsets.set(archived, offset=archived.stat().st_size, inode=archived.stat().st_ino)
        archive = archived.rename(archived.with_suffix(".jsonl.deleted.1"))
        real_open = Path.open
        def read(path, *args, **kwargs):
            if path == blocked:
                raise PermissionError(13, "blocked", str(path))
            return real_open(path, *args, **kwargs)

        rows = [("app", f"openclaw:main:web:{n}", {"nativeSessionId": n}) for n in names]
        with mock.patch.object(adapter, "_OPENCLAW_AGENTS_DIR", self.root), \
                mock.patch.object(adapter, "iter_sessionslist_rows", return_value=rows), \
                mock.patch.object(telemetry, "service", return_value=self.service), \
                mock.patch.object(watcher, "_watcher", mock.Mock(sources=[source])):
            with mock.patch.object(Path, "open", read):
                list(source.poll_events())
            archive.unlink()
            ctx = mock.Mock()
            ctx.display.side_effect = str
            self.assertIn(f"usage.source_unreadable:{blocked}", [f.problem_key for f in liveness.usage(ctx)])
            def retained_tokens():
                return dict(self.service.store.db.execute(
                    "select native,json_extract(payload,'$[1].tokens.input') from native_project_usage"))
            self.assertEqual(retained_tokens(), {"archived": 105, "last": 7})
            list(source.poll_events())
            self.assertFalse(source.failed_files)
            self.assertEqual(retained_tokens(), {"archived": 105, "blocked": 100, "last": 7})

    def test_native_database_history_survives_removal_and_cursor_replay(self) -> None:
        from services import telemetry
        from services.cowork_agent.adapters.hermes.usage import project_usage as adapter
        path = self.root / "native.db"
        db = sqlite3.connect(path)
        db.execute("create table messages(id integer, session_id, role, content, tool_calls, timestamp)")
        db.execute("insert into messages values(1, 'h', 'user', '', null, 1700000000)")
        db.execute("insert into messages values(2, 'h', 'assistant', '', null, 1700000001)")
        db.commit()
        db.close()
        rows = {"key": {"nativeSessionId": "h", "_project_id": "p"}}
        with mock.patch.object(telemetry, "service", return_value=self.service):
            source = adapter.Source(replay=True)
            list(source._poll_profile("default", path, {"h": "p"}))
            before = dict(adapter.observed(rows))
            self.assertEqual(sum(d["messages"]["total"] for d in before["h"][2].values()), 2)
            source = adapter.Source(replay=True)
            self.assertEqual(list(source._poll_profile("default", path, {"h": "p"})), [])
            path.unlink()
            telemetry.service.return_value = Service(self.root / "telemetry.db")
            self.assertEqual(dict(adapter.observed(rows)), before)

    def test_mixed_project_keeps_native_index_fields_and_stored_session(self) -> None:
        from routers.cowork_agent.bff import _usage_views as views
        from services import telemetry
        from services.telemetry.project_events import rollup

        _write(self.claude / "p" / "stored.jsonl", [_reply(_at(0, 8), "m", 12, 8)])
        self.service.reader.refresh(self.runtimes)
        keep = {("claude_code", "stored")}
        key = "hermes:project:web:local"
        row = {"backend": "hermes", "nativeSessionId": "local", "messageCount": 4,
               "usage": {"input_tokens": 11}, "updatedAt": 1700000000000, "_project_id": "project"}
        with mock.patch.object(telemetry, "runtimes", return_value=[*self.runtimes, runtime("hermes")]), \
                mock.patch.object(telemetry, "project_sessions", return_value={next(iter(keep)): "project"}), \
                mock.patch.object(telemetry, "usage", return_value=Usage(self.service.store, self.runtimes, keep)):
            scope = views.Scope("project", {key: row})
        scope.native_rows = {key: row}
        scope.native_stats = rollup([])
        detail = views.one_session(scope, "local")
        self.assertEqual((detail.sessionId, detail.sessionFile, detail.messageCounts.total),
                         (key, "local.jsonl", 4))
        self.assertEqual(views.one_session(scope, "stored").totalTokens, 20)
        self.assertEqual(json.loads(views.summary(scope, 5, None, None).body)["totalTokens"], 31)
        self.assertEqual(views.sessions(scope).count, 2)
        self.assertEqual(views.summary_card(scope, 5).totalTokens, 20)
        self.assertEqual(views.analytics(scope, 5, None, None).stats.totalTokens, 20)
        self.assertEqual(views.dashboard(scope, 5)["total_sessions"], 2)

    def test_indexed_sessions_without_records_remain_visible(self) -> None:
        from routers.cowork_agent.bff import _usage_views as views
        from services import telemetry

        _write(self.claude / "p" / "stored.jsonl", [_reply(_at(0, 8), "m", 12, 8)])
        self.service.reader.refresh(self.runtimes)
        keep = {("claude_code", "stored")}
        rows = {f"{rt}:project:web:{native}": {
            "backend": rt, "nativeSessionId": native, "messageCount": 4,
            "usage": {"input_tokens": 7}, "lastActivity": 1700000000000, "_project_id": "project",
        } for rt, native in (("claude_code", "stored"), ("claude_code", "empty"), ("grokbot", "bot"))}
        for project in ("project", None):
            with mock.patch.object(telemetry, "runtimes", return_value=self.runtimes), \
                    mock.patch.object(telemetry, "project_sessions", return_value={next(iter(keep)): "project"}), \
                    mock.patch.object(telemetry, "usage", return_value=Usage(self.service.store, self.runtimes, keep)):
                scope = views.Scope(project, rows)
            with mock.patch.object(scope.usage, "list_sessions", side_effect=AssertionError("must not aggregate")):
                self.assertEqual(len(scope.native_rows), 2)
            listed = views.sessions(scope, with_project=project is None)
            self.assertEqual(listed.count, 3)
            self.assertEqual({s.sessionId for s in listed.sessions}, set(rows))
            self.assertEqual(sum(s.totalTokens for s in listed.sessions), 34)
            for item in listed.sessions:
                if not item.sessionId.endswith(":stored"):
                    self.assertEqual((item.messageCount, item.lastActivity), (4, 1700000000000))
            for native in ("empty", "bot"):
                detail = views.one_session(scope, native)
                self.assertEqual(detail.totalTokens, 7)
            self.assertEqual(json.loads(views.summary(scope, 5, None, None).body)["sessionCount"], 3)
            scope.native_rows["grokbot:project:web:bot"]["messageCount"] = 5
            changed = json.loads(views.summary(scope, 5, None, None).body)
            self.assertEqual(changed["sessionCount"], 3)
            self.assertEqual(changed["messageCounts"]["total"], 10)
            self.assertEqual(views.dashboard(scope, 5)["total_sessions"], 3)
            self.assertEqual(views.sessions(scope, agent_id="different").count, 0)

    def test_index_runtime_metadata_does_not_duplicate_a_stored_session(self) -> None:
        from routers.cowork_agent.bff import _usage_views as views
        from services import telemetry

        _write(self.claude / "p" / "shared.jsonl", [_reply(_at(0, 8), "m", 12, 8)])
        self.service.reader.refresh(self.runtimes)
        keep = {("claude_code", "shared")}
        for backend, collision in ((None, False), ("old_runtime", False), ("claude_code", True)):
            rows = {"claude_code:project:web:a": {
                "backend": backend, "nativeSessionId": "shared", "_project_id": "project"}}
            if collision:
                rows["grokbot:project:web:b"] = {
                    "backend": "grokbot", "nativeSessionId": "shared", "_project_id": "project"}
            with mock.patch.object(telemetry, "runtimes", return_value=self.runtimes), \
                    mock.patch.object(telemetry, "project_sessions", return_value={next(iter(keep)): "project"}), \
                    mock.patch.object(telemetry, "usage", return_value=Usage(self.service.store, self.runtimes, keep)):
                scope = views.Scope("project", rows)
                listed = views.sessions(scope)
                self.assertEqual(listed.count, 2 if collision else 1)
                self.assertEqual({s.sessionId for s in listed.sessions}, set(rows))
                self.assertEqual(sum(s.totalTokens for s in listed.sessions), 20)

    def test_project_and_space_summary_accept_empty_windows(self) -> None:
        from types import SimpleNamespace
        from routers.cowork_agent.bff import _usage_views as views

        cases = (
            ([], 30, None, None),
            ([_reply(_at(60, 8), "old", 10, 2)], 30, None, None),
            ([_reply(_at(0, 8), "current", 10, 2)], None, "2020-01-01", "2020-01-31"),
        )
        for records, days, start, end in cases:
            _write(self.claude / "p" / "empty-window.jsonl", records)
            usage = self.usage()
            for workspace in (False, True):
                scope = SimpleNamespace(usage=usage, native_links={}, native_rows={}, native_stats={}, keys={}, workspace=workspace)
                result = json.loads(views.summary(scope, days, start, end).body)
                self.assertEqual(result["totalTokens"], 0)
                self.assertEqual(result["sessionCount"], 0)
                self.assertEqual(result["sessions"], [])
                self.assertEqual(result["sessionId"], "all-projects" if workspace else "all")
                analytics = views.analytics(scope, days, start, end)
                empty = views.native_views.analytics({}, {}, days or 5)
                self.assertEqual(analytics.costAndTokens, empty.costAndTokens)
                self.assertEqual(analytics.messages, empty.messages)
                self.assertEqual(analytics.performance, empty.performance)

    def test_sync_since_date_skips_old_sessions_and_filters_entries_at_midnight(self) -> None:
        from services.telemetry.query import Totals

        _write(self.claude / "p" / "old.jsonl", [_reply(_at(2, 10), "old", 100, 20)])
        _write(self.claude / "p" / "current.jsonl",
               [_reply(_at(1, 23), "earlier", 5, 3), _reply(_at(0, 0), "midnight", 3, 4)])
        self.service.reader.refresh(self.runtimes)
        views = Totals(self.service.store, [self.runtimes[0]])
        today = _at(0, 0)[:10]
        expected = views.sync_payload()[today]
        payload = views.sync_payload(since_date=today)
        self.assertEqual(payload[today], expected)
        self.assertEqual(payload["__session_dates__"], {today: 1})

    def test_native_reads_observe_changes_immediately(self) -> None:
        from services import telemetry
        module = mock.Mock()
        module.summary_card.side_effect = [1, 2]
        with mock.patch.object(telemetry, "runtime", return_value=mock.Mock(served=False, module=module)):
            views = telemetry.runtime_views("native")
            self.assertEqual([views.summary_card(), views.summary_card()], [1, 2])

    def test_edited_and_invalid_prices_leave_usage_visible(self) -> None:
        from services.telemetry import pricing
        path = self.root / "prices.json"
        prices = self.runtimes[0].module.PRICING
        data = json.loads(prices.path.read_text())
        _write(self.claude / "p" / "s.jsonl", [_reply(_at(0, 8), "m1", 100, 10)])
        self.service.reader.refresh(self.runtimes)
        provider = self.runtimes[0]
        def amounts():
            self.service.store.price_missing(provider)
            return self.service.store.db.execute("select fresh,output,cost from calls").fetchone()
        try:
            with mock.patch.object(prices, "path", path):
                for rate in [2, 8]:
                    data["models"]["claude-opus-5-5"]["input"] = rate
                    path.write_text(json.dumps(data))
                    pricing.reload_rates()
                    self.assertEqual(amounts(), (100, 10, (100 * rate + 200) / 1e6))
                path.write_text("{")
                pricing.reload_rates()
                self.assertTrue(pricing.error)
                self.assertEqual(amounts(), (100, 10, None))
                self.assertTrue(self.runtimes[1].module.PRICING.data["models"])
                self.assertIsNone(self.runtimes[1].module.PRICING.error)
        finally:
            pricing.reload_rates()

    def test_provider_prices_and_unknown_model(self) -> None:
        from services.telemetry.records import Call
        provider = runtime("codex")
        for tokens, rate in ((272000, 8), (272001, 16)):
            self.assertAlmostEqual(provider.price(Call("s", _at(0, 8), "gpt-6.2-astra", tokens, 0)),
                                   tokens * rate / 1e6)
        for name, model, expected in (("codex", "gpt-6.2-astra", 76.8),
                                      ("antigravity", "Gemini 4 Carbon (Low)", 24.2)):
            provider = runtime(name)
            self.assertAlmostEqual(provider.price(Call("s", _at(0, 8), model, 10**6, 10**6, 10**6)), expected)
            self.assertIsNone(provider.price(Call("s", _at(0, 8), "unlisted", 100, 50)))

    def test_file_failure_is_visible_in_doctor_without_a_sync_key(self) -> None:
        from services import telemetry
        from services.doctor import liveness
        path = _write(self.claude / "p" / "failed.jsonl", [_reply(_at(0, 9), "m", 1, 1)])
        with mock.patch.object(self.service.reader, "_read", side_effect=PermissionError()), \
                mock.patch.object(telemetry, "_service", self.service), \
                mock.patch.object(liveness, "_usage_token_present", return_value=False):
            self.service.reader.refresh(self.runtimes)
            ctx = mock.Mock()
            ctx.display.side_effect = str
            self.assertEqual([f.path for f in liveness.usage(ctx)], [path])
        self.service.reader.refresh(self.runtimes)
        self.assertEqual(self.service.reader.failed_files, ())

    def test_two_runtimes_days_add_up_to_the_headline(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [
            _reply(_at(1, 9), "m1", 100, 10, cache_r=40),
            _reply(_at(0, 9), "m2", 200, 20, cache_r=80),
        ])
        uuid = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
        CodexTests.rollout(self, uuid, uuid, [
            {"type": "turn_context", "timestamp": _at(0, 8), "payload": {"model": "gpt-5.5"}},
            CodexTests.count(_at(0, 9, 30), 1000, 600, 50, 1050),
        ])
        d = self.dashboard(2)
        self.assertEqual([day["total_tokens"] for day in d["daily"]], [
            {"input": 100, "output": 10, "reasoning": 0, "cache_read": 40, "cache_write": 0},
            {"input": 600, "output": 70, "reasoning": 0, "cache_read": 680, "cache_write": 0},
        ])
        total = {k: sum(day["total_tokens"][k] for day in d["daily"]) for k in d["total_tokens"]}
        self.assertEqual(total, d["total_tokens"])
        self.assertEqual(d["total_sessions"], 2)

    def test_a_broken_runtime_is_left_out_and_the_others_still_answer(self) -> None:
        _write(self.claude / "p" / "s1.jsonl", [_reply(_at(0, 9), "m1", 5, 1)])
        with mock.patch.object(self.runtimes[1].module, "discover", side_effect=OSError("gone")):
            self.assertEqual(self.dashboard()["total_tokens"]["input"], 5)



class KeyedTests(_ServiceTest):
    # a store holding many sources (one database of conversations)
    def setUp(self) -> None:
        super().setUp()
        from types import SimpleNamespace
        from services.telemetry.records import Call
        from services.telemetry.runtimes import _describe
        self.store_file = self.root / "sessions.db"
        self.store_file.write_text("")
        self.stamp, self.sources, self.reads = 1, {}, []

        def read_source(path, key):
            self.reads.append(key)
            if key not in self.sources:
                return None
            tokens = self.sources[key][1]
            return [Call(key, _at(0, 9), "model", tokens, 0, id=f"{key}-call")]
        self.module = SimpleNamespace(
            READ="keyed", RUNTIME={"cost": "reported"}, discover=lambda: [str(self.store_file)],
            stamp=lambda path: self.stamp, sources=lambda path: {k: v[0] for k, v in self.sources.items()},
            read_source=read_source,
            read_whole=lambda path: [Call(k, _at(0, 9), "model", v[1], 0, id=f"{k}-call") for k, v in self.sources.items()])
        self.runtimes = [_describe("keyed_fake", self.module)]

    def tokens(self) -> int:
        self.reads.clear()
        return self.dashboard()["total_tokens"]["input"]

    def test_only_a_changed_source_is_read_again(self) -> None:
        self.sources = {"a": (1, 10), "b": (1, 20)}
        store = self.service.store
        with mock.patch.object(store, "commit", wraps=store.commit) as commit:
            self.assertEqual(self.tokens(), 30)
            commit.assert_called_once()
        self.assertEqual(sorted(self.reads), ["a", "b"])
        self.sources["a"] = (2, 15)
        self.assertEqual(self.tokens(), 30)       # the store's stamp didn't move: nothing is asked
        self.assertEqual(self.reads, [])
        self.stamp += 1
        self.assertEqual(self.tokens(), 35)
        self.assertEqual(self.reads, ["a"])

    def test_a_source_that_disappears_keeps_its_usage(self) -> None:
        self.sources = {"a": (1, 10), "b": (1, 20)}
        self.assertEqual(self.tokens(), 30)
        del self.sources["b"]
        self.stamp += 1
        self.assertEqual(self.tokens(), 30)
        self.sources = {"a": (2, 11)}
        self.module.sources = lambda path: {"a": 2, "b": 2}       # listed, then gone before it is read
        self.stamp += 1
        self.assertEqual(self.tokens(), 31)
        self.assertEqual(sorted(self.reads), ["a", "b"])

    def test_switching_from_whole_to_keyed_counts_each_call_once(self) -> None:
        from types import SimpleNamespace
        from services.telemetry.runtimes import _describe
        self.sources = {"a": (1, 10), "b": (1, 20)}
        self.runtimes = [_describe("keyed_fake", SimpleNamespace(**{**vars(self.module), "READ": "whole",
                                                                     "sources": None, "read_source": None}))]
        self.assertEqual(self.tokens(), 30)
        self.runtimes = [_describe("keyed_fake", self.module)]
        self.assertEqual(self.tokens(), 30)
        self.assertEqual(sorted(self.reads), ["a", "b"])
        self.sources["b"] = (2, 25)
        self.stamp += 1
        self.assertEqual(self.tokens(), 35)
        self.assertEqual(self.reads, ["b"])

    def test_a_store_moved_with_its_home_is_read_as_the_same_store(self) -> None:
        self.module.source_identity = lambda path: "one store"
        self.sources = {"a": (1, 10), "b": (1, 20)}
        self.assertEqual(self.tokens(), 30)
        moved = self.root / "moved.db"
        self.store_file.rename(moved)
        self.module.discover = lambda: [str(moved)]
        self.assertEqual(self.tokens(), 30)
        self.assertEqual(sorted(self.reads), ["a", "b"])
        with self.service.reader.store.lock:
            paths = [p for (p,) in self.service.reader.store.db.execute("select path from files")]
        self.assertTrue(all(p.startswith(str(moved)) for p in paths), paths)
        self.sources["a"] = (2, 15)
        self.stamp += 1
        self.assertEqual(self.tokens(), 35)
        self.assertEqual(self.reads, ["a"])


if __name__ == "__main__":
    unittest.main()
