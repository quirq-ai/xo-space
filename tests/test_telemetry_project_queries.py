"""Project reads use session indexes without changing projected answers."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from services.telemetry import Service, Usage
from services.telemetry.query import Totals
from services.telemetry.records import Call, Prompt, Session, Tool
from services.telemetry.runtimes import Runtime
from services.telemetry.store import Store
from tests.usage_clock import frozen_today


class ProjectQueriesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "telemetry.db")
        self.addCleanup(self.store.db.close)
        self.addCleanup(self.store.reader().close)
        self.runtimes = [Runtime(n, None, "lines", n, n, "reported") for n in ("alpha", "beta")]
        self.enterContext(frozen_today("2026-12-03T12:00:00"))
        self.window = {"days": 3, "tz": "utc"}             # 2026-12-01 to today, 2026-12-03
        for n in ("alpha", "beta"):
            self.store.db.execute("begin immediate")
            records = []
            for s in ("root", "root/child", "other", "orphan"):
                records += [Prompt(s, "2026-12-02T12:00:00Z", id=s),
                            Call(s, "2026-12-02T12:00:01Z", "model", 10, 2, id=s, cost=0.1),
                            Tool(s, s, "2026-12-02T12:00:01Z", "read", call=s)]
            records.append(Session("untimed"))
            self.store.write(n, 1, records)
            self.store.commit()
        self.store.db.execute("update sessions set parent=99999 where native='orphan'")

    def answers(self, totals):
        return [totals.summary_card(window=self.window), totals.analytics(window=self.window),
                totals.summary(window=self.window), totals.list_sessions(), totals.dashboard(window=self.window)]

    def test_narrow_matches_full_selection(self):
        keeps = [None, set(), {("alpha", "missing")}, {("alpha", "untimed")},
                 {("alpha", "root")}, {("alpha", "root"), ("beta", "root")},
                 {("alpha", "orphan")}, {("alpha", "root/child")}]
        for keep in keeps:
            with self.subTest(keep=keep):
                old = Totals(self.store, self.runtimes, keep)
                new = Totals(self.store, self.runtimes, keep, narrow=True)
                self.assertEqual(new.rows, old.rows)
                self.assertEqual(self.answers(new), self.answers(old))
                for native in ("root", "orphan", "untimed", "missing"):
                    self.assertEqual(new.get_session(native, window=self.window),
                                     old.get_session(native, window=self.window))
        # the window holds the fixture's day, so the dashboards compared above are not two empty ones
        self.assertGreater(Totals(self.store, self.runtimes).dashboard(window=self.window)["total_tokens"]["input"], 0)
        for keep in (None, {("alpha", "root")}, set()):
            combined = Usage(self.store, self.runtimes, keep)
            self.assertEqual(combined.get_session("root", window=self.window),
                             Totals(self.store, self.runtimes, keep).get_session("root", window=self.window))

    def test_project_queries_and_single_session_never_scan_space(self):
        db = self.store.reader()
        statements = []
        db.set_trace_callback(statements.append)
        try:
            self.answers(Totals(self.store, self.runtimes, {("alpha", "root")}, narrow=True))
            Usage(self.store, self.runtimes).get_session("root", window=self.window)
            from services import telemetry
            from routers.cowork_agent.usage import _usage
            from starlette.requests import Request
            from types import SimpleNamespace
            service = SimpleNamespace(store=self.store, refresh=lambda **kw: None)
            with patch.object(telemetry, "service", return_value=service), \
                    patch.object(telemetry, "runtime", return_value=self.runtimes[0]):
                request = Request({"type": "http", "path_params": {"name": "alpha", "session_id": "root"}})
                _usage(request).get_session("root", window=self.window)
        finally:
            db.set_trace_callback(None)
        plans = [row[3] for sql in statements if sql.lower().startswith("select")
                 for row in db.execute("explain query plan " + sql)]
        self.assertTrue(any("sessions_parent" in p for p in plans), plans)
        for plan in plans:
            self.assertNotRegex(plan, r"SCAN (?:s|k|c|sessions)(?: |$)")
            if "day_usage" in plan or "day_tools" in plan:
                self.assertIn("_session (session=", plan)

    def test_existing_database_gets_parent_index(self):
        self.store.db.execute("drop index sessions_parent")
        reopened = Store(self.store.path)
        try:
            self.assertIn("sessions_parent", {r[1] for r in reopened.db.execute("pragma index_list(sessions)")})
        finally:
            reopened.db.close()

    def test_built_project_indexes_can_be_read_while_collection_holds_lock(self):
        service = Service(self.store.path)
        self.addCleanup(service.store.db.close)
        service._ready.set()
        expected = {("alpha", "root"): "project"}
        with patch.object(service, "_read_projects", return_value=expected):
            self.assertEqual(service.projects(), expected)
        done = threading.Event()
        answers = []
        def read():
            answers.extend([service.projects(), service.projects("project"), service.projects("missing")])
            done.set()
        worker = threading.Thread(target=read)
        try:
            with service._refreshing:
                worker.start()
                self.assertTrue(done.wait(1), "warm reads waited for the collection lock")
        finally:
            worker.join()
        self.assertEqual(answers, [expected, expected, {}])

    def test_project_groups_rebuild_together_and_return_copies(self):
        service = Service(self.store.path)
        self.addCleanup(service.store.db.close)
        self.addCleanup(service.store.reader().close)
        service._ready.set()
        original = service._read_projects
        def read():
            self.assertTrue(service._refreshing.locked())
            return original()
        with patch.object(service, "_read_projects", side_effect=read), \
                patch("services.cowork_agent.visualizer.project_index.project_id_for_cwd", side_effect=lambda p: p), \
                patch("services.telemetry.runtimes", return_value=[]), \
                patch.object(service.reader, "refresh", return_value=0):
            service._imported = True
            service.store.db.execute("update sessions set project='first' where runtime='alpha' and native='root'")
            current = {("alpha", "root"): "first"}
            service.projects("first").clear()
            self.assertEqual(service.projects("first"), current)
            changes = [
                ("insert into sessions(runtime,native,project) values('beta','added','first')",
                 {("alpha", "root"): "first", ("beta", "added"): "first"}),
                ("update sessions set project='second' where native='added'",
                 {("alpha", "root"): "first", ("beta", "added"): "second"}),
                ("delete from sessions where native='added'", current),
            ]
            for sql, current in changes:
                service.store.db.execute(sql)
                service.refresh()
                self.assertEqual(service.projects(), current)
                for project in ("first", "second", "missing"):
                    self.assertEqual(service.projects(project), {k: v for k, v in current.items() if v == project})
