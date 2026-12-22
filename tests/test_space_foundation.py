"""The Space foundation under ``services/inbox`` and ``services/connections``:
the file primitives in ``services/storage`` (and the aliases at their former
paths), ``services/timestamps``, ``services/errors`` with its BFF glue in
``routers/cowork_agent/bff/errors.py``, and the new-events listener registry
that replaced the connections -> inbox import."""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from routers.cowork_agent.bff import errors as bff_errors
from services import timestamps
from services.connections import poller
from services.connections import service as connections_service
from services.connections import store as connections_store
from services.inbox import service as inbox_service
from services.inbox import store as inbox_store
from services.storage import atomic_write, flock, paths, reader
from utils import runtime_env

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class StorageMoveTests(unittest.TestCase):
    OLD_TO_NEW = {
        "services.cowork_agent.visualizer.flock": flock,
        "services.cowork_agent.visualizer.atomic_write": atomic_write,
        "services.cowork_agent.visualizer.reader": reader,
        "services.cowork_agent.local_state": paths,
    }

    def test_former_paths_are_the_storage_modules_not_copies(self) -> None:
        for old, new in self.OLD_TO_NEW.items():
            with self.subTest(old=old):
                self.assertIs(importlib.import_module(old), new)
                self.assertIs(sys.modules[old], new)
        self.assertIs(paths.quirq_state_dir, runtime_env.quirq_state_dir)


class TimestampsTests(unittest.TestCase):
    def test_parse_ts_accepts_z_offset_and_naive_as_utc(self) -> None:
        z = timestamps.parse_ts("2026-09-10T10:00:00Z")
        self.assertEqual(z, datetime(2026, 9, 10, 10, tzinfo=timezone.utc))
        self.assertEqual(z, timestamps.parse_ts("2026-09-10T10:00:00+00:00"))
        self.assertEqual(z, timestamps.parse_ts("2026-09-10T12:00:00+02:00"))
        self.assertEqual(z, timestamps.parse_ts("2026-09-10T10:00:00"))
        self.assertEqual(z, timestamps.parse_ts("  2026-09-10T10:00:00z "))
        self.assertEqual(z.tzinfo, timezone.utc)
        for bad in (None, "", "   ", "garbage", 1726000000, "2026-13-40T00:00:00Z"):
            self.assertIsNone(timestamps.parse_ts(bad), bad)

    def test_iso_aware_and_now_iso_write_the_one_format(self) -> None:
        naive = datetime(2026, 9, 10, 10, 30, 5)
        self.assertEqual(timestamps.iso(naive), "2026-09-10T10:30:05Z")
        plus_two = datetime(2026, 9, 10, 12, 30, 5, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(timestamps.iso(plus_two), "2026-09-10T10:30:05Z")
        self.assertEqual(timestamps.aware(naive), datetime(2026, 9, 10, 10, 30, 5, tzinfo=timezone.utc))
        self.assertEqual(timestamps.aware(plus_two), timestamps.aware(naive))
        self.assertEqual(timestamps.parse_ts(timestamps.iso(naive)), timestamps.aware(naive))
        self.assertRegex(timestamps.now_iso(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(timestamps.EPOCH, datetime(1970, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(timestamps.TS_FORMAT, "%Y-%m-%dT%H:%M:%SZ")


class ServiceErrorTests(unittest.TestCase):
    def test_http_error_maps_status_and_detail(self) -> None:
        exc = bff_errors.http_error(connections_store.ConnectionsError("unknown_toolkit", "Unknown toolkit.", 404))
        self.assertIsInstance(exc, HTTPException)
        self.assertEqual((exc.status_code, exc.detail), (404, {"code": "unknown_toolkit", "message": "Unknown toolkit."}))
        exc = bff_errors.http_error(inbox_store.InboxError("invalid_value", "bad"))
        self.assertEqual((exc.status_code, exc.detail), (400, {"code": "invalid_value", "message": "bad"}))

    def test_forbid_extra_rejects_unknown_keys(self) -> None:
        class Body(bff_errors.ForbidExtra):
            status: str

        self.assertEqual(Body(status="seen").status, "seen")
        with self.assertRaises(ValidationError):
            Body(status="seen", extra=1)


class NewEventsListenerTests(unittest.TestCase):
    """``connections.service.poll_now`` tells registered listeners when a poll
    collected something; the inbox registers one at import. The registry is
    restored after every test."""

    OUTCOME = {"toolkit": "gmail", "polled": True, "new_events": 2, "error": None, "skipped": None}

    def setUp(self) -> None:
        self._saved = list(connections_service._new_events_listeners)
        self.loop = asyncio.new_event_loop()

    def tearDown(self) -> None:
        connections_service._new_events_listeners[:] = self._saved
        self.loop.close()

    def run_(self, coro):
        return self.loop.run_until_complete(coro)

    def test_registration_is_by_identity_and_idempotent(self) -> None:
        async def fn(toolkit: str) -> None:
            pass

        connections_service._new_events_listeners[:] = []
        connections_service.register_new_events_listener(fn)
        connections_service.register_new_events_listener(fn)
        self.assertEqual(connections_service._new_events_listeners, [fn])
        self.assertIn("register_new_events_listener", connections_service.__all__)

    def test_the_inbox_registers_its_ingest_once_at_import(self) -> None:
        self.assertEqual(self._saved.count(inbox_service._ingest_after_poll), 1)
        importlib.import_module("services.inbox.service")
        importlib.import_module("services.inbox")
        self.assertEqual(connections_service._new_events_listeners.count(inbox_service._ingest_after_poll), 1)

    def test_poll_now_awaits_every_listener_with_the_toolkit_only_when_something_arrived(self) -> None:
        first, second = AsyncMock(), AsyncMock()
        connections_service._new_events_listeners[:] = [first, second]
        with patch.object(poller, "poll_connection", new=AsyncMock(return_value=self.OUTCOME)):
            self.assertEqual(self.run_(connections_service.poll_now("gmail")), self.OUTCOME)
        first.assert_awaited_once_with("gmail")
        second.assert_awaited_once_with("gmail")
        for outcome in ({**self.OUTCOME, "new_events": 0},
                        {**self.OUTCOME, "polled": False, "new_events": 0, "skipped": "busy"}):
            first.reset_mock()
            second.reset_mock()
            with patch.object(poller, "poll_connection", new=AsyncMock(return_value=outcome)):
                self.assertEqual(self.run_(connections_service.poll_now("gmail")), outcome)
            first.assert_not_awaited()
            second.assert_not_awaited()

    def test_a_failing_listener_is_logged_by_name_and_the_rest_still_run(self) -> None:
        async def broken(toolkit: str) -> None:
            raise OSError("disk")

        after = AsyncMock()
        connections_service._new_events_listeners[:] = [broken, after]
        with patch.object(poller, "poll_connection", new=AsyncMock(return_value=self.OUTCOME)), \
             self.assertLogs(connections_service.logger, level="WARNING") as logs:
            self.assertEqual(self.run_(connections_service.poll_now("gmail")), self.OUTCOME)
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertIn("broken", message)
        self.assertIn("gmail", message)
        self.assertIsNotNone(logs.records[0].exc_info)
        after.assert_awaited_once_with("gmail")

    def test_cancellation_inside_a_listener_propagates(self) -> None:
        async def cancelled(toolkit: str) -> None:
            raise asyncio.CancelledError

        connections_service._new_events_listeners[:] = [cancelled]
        with patch.object(poller, "poll_connection", new=AsyncMock(return_value=self.OUTCOME)):
            with self.assertRaises(asyncio.CancelledError):
                self.run_(connections_service.poll_now("gmail"))

    def test_connections_never_imports_the_inbox(self) -> None:
        for path in sorted((ROOT / "services" / "connections").glob("*.py")):
            with self.subTest(file=path.name):
                self.assertNotIn("services.inbox", path.read_text(encoding="utf-8"))
        src = read("services/inbox/service.py")
        self.assertIn("connections_service.register_new_events_listener(_ingest_after_poll)", src)


if __name__ == "__main__":
    unittest.main()
