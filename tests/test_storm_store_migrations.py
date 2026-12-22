"""The store's checks on open and on migration (W11, the gaps left in 454478a).

A store at this build's schema version is compared whole, not by its columns
only: CHECK constraints (as a multiset, since ALTER TABLE rewrites a table's
SQL), indexes with their WHERE, foreign keys, views and triggers. A
migration also runs SQLite's foreign-key and integrity checks before it
commits. A refused store that holds rows is never called disposable, and a
fault in this build's own checking code refuses the store instead of
crashing the boot.
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from services.cowork_agent.storm.store import SCHEMA_VERSION, Store, StoreRefused
from services.cowork_agent.storm.store import db, migrations
from tests.test_storm_store import V1_SAMPLE, _Temp, columns_of, digest, load_sample

SCHEMA = db.SCHEMA_FILE.read_text(encoding="utf-8")
#: threads.state as schema.sql declares it: a column with a CHECK of its own.
STATE = ("    state         TEXT NOT NULL CHECK (state IN ('working', 'needs_reply', 'needs_approval', 'done', "
         "'failed',\n                                                 'resolved', 'paused')),\n")
DB_LOG = "services.cowork_agent.storm.store.db"


def memory(schema: str) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema)
    return conn


def migrated_v1() -> sqlite3.Connection:
    """The v1 sample brought to this build's schema the way a real store is."""
    conn = memory(V1_SAMPLE.read_text(encoding="utf-8"))
    conn.executescript("BEGIN;\n" + "\n".join(migrations.steps_from(1, SCHEMA_VERSION)) + "\nCOMMIT;")
    return conn


def changed(old: str, new: str, schema: str = SCHEMA) -> str:
    assert schema.count(old) == 1, f"{old!r} isn't in schema.sql exactly once"
    return schema.replace(old, new)


def row_counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                                             "'sqlite_%'")]
        return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


class CheckConstraintTests(unittest.TestCase):
    def test_constraints_read_the_same_whatever_their_order_spacing_case_and_comments(self) -> None:
        one = ("CREATE TABLE t (a TEXT CHECK (a IN ('x', 'y')),   -- a check (not one)\n"
               "  b INT, /* check (b) */ CHECK(b>0))")
        other = "create table t (b int, a text check(a in ('x','y')), check ( b > 0 ))"
        self.assertEqual(db._checks(one), db._checks(other))
        self.assertEqual(db._checks(one), ("a in ( 'x' , 'y' )", "b > 0"))

    def test_a_paren_or_the_word_check_inside_a_string_or_a_name_is_not_a_constraint(self) -> None:
        sql = "CREATE TABLE t (a TEXT CHECK (a <> ')' AND a <> 'CHECK (x)'), checked_at TEXT, check_ok INT)"
        self.assertEqual(db._checks(sql), ("a <> ')' and a <> 'CHECK (x)'",))

    def test_a_value_spelled_differently_is_another_constraint(self) -> None:
        self.assertNotEqual(db._checks("CREATE TABLE t (a CHECK (a = 'x'))"),
                            db._checks("CREATE TABLE t (a CHECK (a = 'X'))"))

    def test_a_new_store_and_a_migrated_one_have_the_same_constraints(self) -> None:
        """ALTER TABLE wrote the migrated threads table's SQL in another
        order; its constraints still compare equal to a new store's."""
        fresh, old = memory(SCHEMA), migrated_v1()
        self.addCleanup(fresh.close)
        self.addCleanup(old.close)
        self.assertNotEqual(
            old.execute("SELECT sql FROM sqlite_master WHERE name = 'threads'").fetchone(),
            fresh.execute("SELECT sql FROM sqlite_master WHERE name = 'threads'").fetchone())
        self.assertIn("summary is null or length ( summary ) <= 90", db._structure(old).tables["threads"].checks)
        self.assertEqual(db._structure(old), db._structure(fresh))
        self.assertIsNone(db._structure_difference(old))

    def test_a_dropped_column_takes_its_own_check_and_matches_a_schema_that_never_had_it(self) -> None:
        """ALTER TABLE ... DROP COLUMN (how W1 drops threads.state once it is
        derived): on a new store and on a migrated one alike, what is left
        is exactly a schema written without that column."""
        never_had_it = memory(SCHEMA)
        self.addCleanup(never_had_it.close)
        want = db._structure(never_had_it)
        for name, conn in (("new", memory(SCHEMA)), ("migrated from v1", migrated_v1())):
            with self.subTest(name):
                self.addCleanup(conn.close)
                conn.execute("ALTER TABLE threads ADD COLUMN state TEXT CHECK (state IN ('working', 'done'))")
                conn.execute("ALTER TABLE threads DROP COLUMN state")
                found = db._structure(conn)
                self.assertFalse([c for c in found.tables["threads"].checks if c.startswith("state")])
                self.assertEqual(found, want)


class CurrentVersionTests(_Temp):
    """A store at this build's version is opened only if it is exactly this
    build's structure, and is left untouched when it isn't."""

    def make(self, schema: str, *, rows: bool) -> None:
        self.db.parent.mkdir(exist_ok=True)
        conn = sqlite3.connect(self.db)
        conn.executescript(f"{schema}\nPRAGMA user_version = {SCHEMA_VERSION};")
        if rows:
            conn.execute("INSERT INTO chats (id, kind, created_at) VALUES ('chat_1', 'workspace', 't')")
            conn.commit()
        conn.close()

    async def test_a_store_that_differs_beyond_its_columns_is_refused_untouched(self) -> None:
        cases = (
            ("a CHECK lost a value", changed("'open', 'warn', 'closed', 'paid'", "'open', 'warn', 'closed'"),
             "its pools table's CHECK constraints differ from this build's"),
            ("a CHECK more", changed("    label         TEXT,", "    label         TEXT CHECK (length(label) < 40),"),
             "its threads table's CHECK constraints differ from this build's (has length ( label ) < 40)"),
            ("a partial index lost its WHERE", changed("ON sessions (native_id) WHERE native_id IS NOT NULL",
                                                       "ON sessions (native_id)"),
             "its sessions table's indexes differ"),
            ("a foreign key lost its cascade", changed(
                "chat_id  TEXT PRIMARY KEY REFERENCES chats (id) ON DELETE CASCADE",
                "chat_id  TEXT PRIMARY KEY REFERENCES chats (id)"),
             "its chat_seen table's foreign keys differ"),
            ("a view this build doesn't make",
             SCHEMA + "\nCREATE VIEW open_items AS SELECT id FROM review_items WHERE state = 'open';",
             "its views or triggers differ from this build's (has create view open_items"),
        )
        for case, schema, why in cases:
            with self.subTest(case):
                if self.db.exists():
                    self.db.unlink()
                self.make(schema, rows=False)
                before = digest(self.db)
                with self.assertRaises(StoreRefused) as caught:
                    await Store.open(self.db)
                self.assertIn(why, caught.exception.message)
                self.assertEqual(digest(self.db), before)

    async def test_a_refused_store_that_holds_rows_is_kept_and_an_empty_one_may_go(self) -> None:
        schema = changed("'open', 'warn', 'closed', 'paid'", "'open', 'warn', 'closed'")
        for rows, advice, never in ((True, "Keep the file", "Move it aside"), (False, "Move it aside", "Keep the file")):
            with self.subTest(rows=rows):
                if self.db.exists():
                    self.db.unlink()
                self.make(schema, rows=rows)
                with self.assertRaises(StoreRefused) as caught:
                    await Store.open(self.db)
                self.assertIn(advice, caught.exception.message)
                self.assertNotIn(never, caught.exception.message)

    async def test_a_fault_in_the_comparison_refuses_the_store_instead_of_crashing_the_boot(self) -> None:
        await (await self.open()).close()
        before = digest(self.db)
        with patch.object(db, "_structure", side_effect=TypeError("a bug in this build")), \
                self.assertLogs(DB_LOG, "ERROR"):
            with self.assertRaises(StoreRefused) as caught:
                await Store.open(self.db)
        self.assertIn("couldn't be compared with this build's (TypeError: a bug in this build)",
                      caught.exception.message)
        self.assertEqual(digest(self.db), before)


class MigrationCheckTests(_Temp):
    """What a migration finds before its COMMIT refuses the store, rolled
    back: the file keeps its version and every row."""

    def v1_store(self) -> None:
        self.db.parent.mkdir(exist_ok=True)
        load_sample(self.db, V1_SAMPLE)

    def assert_kept_as_v1(self, rows: dict[str, int], columns: dict) -> None:
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual({t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in rows}, rows)
        self.assertEqual(columns_of(self.db), columns)

    def counts(self) -> dict[str, int]:
        return row_counts(self.db)

    async def test_rows_pointing_nowhere_refuse_the_migration(self) -> None:
        """A row whose parent is gone (written while foreign keys were off)
        is found by foreign_key_check before the COMMIT."""
        self.v1_store()
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
                     "VALUES ('turn_orphan', 'cse_gone', 0, 'wake', 'finished', 't')")
        conn.commit()
        conn.close()
        rows, columns = self.counts(), columns_of(self.db)
        with self.assertRaises(StoreRefused) as caught:
            await Store.open(self.db)
        self.assertIn("rows point at rows that aren't there: 1 in turns (to sessions)", caught.exception.message)
        self.assertIn("Keep the file", caught.exception.message)
        self.assert_kept_as_v1(rows, columns)

    async def test_a_damaged_file_refuses_the_migration(self) -> None:
        """An index page SQLite can't read: the steps never touch it, but
        quick_check finds it before the COMMIT."""
        self.v1_store()
        conn = sqlite3.connect(self.db)
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'events_by_type_ts'").fetchone()[0]
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.close()
        rows, columns = self.counts(), columns_of(self.db)
        with open(self.db, "r+b") as f:
            f.seek(page * (root - 1) + 3)           # the index's root page: its count of cells
            f.write(b"\x7f\x7f")
        with self.assertRaises(StoreRefused) as caught:
            await Store.open(self.db)
        self.assertIn("SQLite's integrity check found", caught.exception.message)
        self.assert_kept_as_v1(rows, columns)

    async def test_a_fault_in_the_check_of_a_migrated_store_refuses_it_rolled_back(self) -> None:
        self.v1_store()
        rows, columns = self.counts(), columns_of(self.db)
        with patch.object(db, "_refuse_unknown", lambda conn, path: 1), \
                patch.object(db, "_structure_difference", side_effect=KeyError("threads")), \
                self.assertLogs(DB_LOG, "ERROR"):
            with self.assertRaises(StoreRefused) as caught:
                await Store.open(self.db)
        self.assertIn("couldn't be compared with this build's (KeyError: 'threads')", caught.exception.message)
        self.assert_kept_as_v1(rows, columns)

    async def test_a_fault_in_the_migrations_own_code_refuses_the_store_rolled_back(self) -> None:
        self.v1_store()
        rows, columns = self.counts(), columns_of(self.db)
        with patch.object(migrations, "_findings", side_effect=ValueError("a bug in this build")), \
                self.assertLogs(DB_LOG, "ERROR"):
            with self.assertRaises(StoreRefused) as caught:
                await Store.open(self.db)
        self.assertIn("ValueError: a bug in this build", caught.exception.message)
        self.assertIn("Nothing in it was changed", caught.exception.message)
        self.assert_kept_as_v1(rows, columns)

    async def test_a_fault_in_the_rehearsal_refuses_the_store_untouched(self) -> None:
        self.v1_store()
        before = digest(self.db)
        with patch.object(migrations, "rehearse", side_effect=RuntimeError("a bug in this build")):
            with self.assertRaises(StoreRefused) as caught:
                await Store.open(self.db)
        self.assertIn("a bug in this build", caught.exception.message)
        self.assertIn("Keep the file", caught.exception.message)
        self.assertEqual(digest(self.db), before)

    async def test_an_empty_older_store_a_step_doesnt_fit_may_be_moved_aside(self) -> None:
        """The keep-it advice is for a store with rows; an older store with
        none holds nothing to keep."""
        self.v1_store()
        conn = sqlite3.connect(self.db)
        for table in self.counts():
            conn.execute(f'DELETE FROM "{table}"')
        conn.execute("CREATE TABLE made (x)")           # what step 2 adds is there already
        conn.commit()
        conn.close()
        with self.assertRaises(StoreRefused) as caught:
            await Store.open(self.db)
        self.assertIn("schema 1 can't be migrated", caught.exception.message)
        self.assertIn("Move it aside", caught.exception.message)


class SchemaThreeTests(_Temp):
    """Schema 3 (record design v2 §7): the founder's intents, the ledger with
    its append-only triggers, and ``review_items.subject`` with its index,
    added by one step to a store of either earlier schema."""

    def older_store(self, version: int) -> Path:
        """The v1 sample, brought to ``version`` by the steps as a build of
        that schema did."""
        path = self.dir / f"v{version}.db"
        load_sample(path, V1_SAMPLE)
        conn = sqlite3.connect(path)
        conn.executescript("BEGIN;\n" + "\n".join(migrations.steps_from(1, version))
                           + f"\nPRAGMA user_version = {version};\nCOMMIT;")
        conn.close()
        return path

    async def test_earlier_stores_migrate_to_current_keeping_every_row(self) -> None:
        await (await self.open()).close()
        fresh = sqlite3.connect(self.db)
        self.addCleanup(fresh.close)
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                path = self.older_store(version)
                before = row_counts(path)
                if version < 3:
                    self.assertNotIn("intents", before)
                await (await Store.open(path)).close()
                after = row_counts(path)
                self.assertEqual({t: after[t] for t in before}, before)
                self.assertEqual((after["intents"], after["ledger"]), (0, 0))
                migrated = sqlite3.connect(path)
                self.addCleanup(migrated.close)
                self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(db._structure(migrated), db._structure(fresh))
                self.assertEqual(migrated.execute("SELECT count(*) FROM review_items WHERE subject IS NULL").fetchone(),
                                 (before["review_items"],))

    async def test_pools_that_kept_their_own_windows_migrate_without_them_keeping_every_row(self) -> None:
        """Schema 3 drops the pools' own copy of usage (``snapshot``, the old
        ``paid_continue_until``): a pool is computed from the space
        advisory's facts. A store whose pools hold both (as :5002's Codex pool
        did, paid since 11-10, its weekly window kept under its old name)
        migrates with every pool's row, and nothing of the old windows can
        hold a pool after it."""
        snapshot = ('{"status": "ok", "window": "weekly", "utilization": 1.0, "overage": true, "windows": '
                    '{"weekly": {"state": "paid", "resets_at": "2026-11-16T06:52:23Z", "since": '
                    '"2026-11-10T05:21:48Z", "utilization": 1.0}}}')
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.older_store(version)
                conn = sqlite3.connect(path)
                conn.execute("INSERT INTO pools (id, state, resets_at, snapshot, paid_continue_until, updated_at) "
                             "VALUES ('codex:acct-4d3aa4c0d340', 'paid', '2026-11-16T06:52:23Z', json(?), "
                             "'2026-11-16T06:52:23Z', '2026-11-10T05:22:02Z')", (snapshot,))
                conn.commit()
                conn.close()
                before = row_counts(path)
                await (await Store.open(path)).close()
                migrated = sqlite3.connect(path)
                self.addCleanup(migrated.close)
                self.assertEqual([r[1] for r in migrated.execute("PRAGMA table_info(pools)")],
                                 ["id", "state", "resets_at", "updated_at"])
                self.assertEqual(row_counts(path)["pools"], before["pools"])
                self.assertIn(("codex:acct-4d3aa4c0d340", "paid", "2026-11-16T06:52:23Z", "2026-11-10T05:22:02Z"),
                              migrated.execute("SELECT id, state, resets_at, updated_at FROM pools").fetchall())
                self.assertIsNone(db._structure_difference(migrated))

    async def test_sessions_retired_before_3_say_legacy_and_live_ones_say_nothing(self) -> None:
        """Schema 3 records why a session was retired (W7); one retired by an
        earlier build reads ``legacy``."""
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.older_store(version)
                conn = sqlite3.connect(path)
                conn.execute("UPDATE sessions SET retired_at = '2026-10-16T00:00:00Z' WHERE id = 'cse_coord0000000'")
                conn.commit()
                conn.close()
                await (await Store.open(path)).close()
                migrated = sqlite3.connect(path)
                self.addCleanup(migrated.close)
                self.assertEqual(dict(migrated.execute("SELECT id, retired_reason FROM sessions")),
                                 {"cse_coord0000000": "legacy", "cse_thread000000": None, "cse_plain0000000": None})
                with self.assertRaises(sqlite3.IntegrityError):
                    migrated.execute("UPDATE sessions SET retired_reason = 'tired' WHERE id = 'cse_thread000000'")

    async def test_a_store_at_3_passes_the_structure_check_and_reopens(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 14)
        migrated = self.older_store(2)
        for path in (self.db, migrated):
            with self.subTest(path.name):
                await (await Store.open(path)).close()
                await (await Store.open(path)).close()        # at 3 now: checked whole, opened as it is
                conn = sqlite3.connect(path)
                self.addCleanup(conn.close)
                self.assertIsNone(db._structure_difference(conn))
                self.assertEqual(sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = "
                                                                   "'trigger'")),
                                 ["ledger_no_delete", "ledger_no_update", "task_reports_no_delete",
                                  "task_reports_no_update"])

    async def test_a_store_at_3_without_the_ledgers_guard_is_refused(self) -> None:
        await (await self.open()).close()
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TRIGGER ledger_no_delete")
        conn.commit()
        conn.close()
        with self.assertRaises(StoreRefused) as caught:
            await Store.open(self.db)
        self.assertIn("its views or triggers differ from this build's (lacks create trigger ledger_no_delete",
                      caught.exception.message)

    def store_at_4_with_intents(self) -> Path:
        """A store as the build before ``always`` left it: schema 4, the
        founder's paid and run intents in it."""
        path = self.older_store(4)
        conn = sqlite3.connect(path)
        conn.executemany("INSERT INTO intents (scope, scope_id, key, value, until, cites, set_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [("space", "", "paid", "ask", None, "cmsg_1", "2026-11-12T08:00:00Z"),
                          ("pool", "codex:acct-1", "paid", "never", "2026-11-17T00:00:00Z", None,
                           "2026-11-12T09:00:00Z"),
                          ("chat", "chat_1", "run", "paused", None, None, "2026-11-12T10:00:00Z")])
        conn.commit()
        conn.close()
        return path

    async def test_a_store_at_4_keeps_its_intents_and_then_holds_always(self) -> None:
        path = self.store_at_4_with_intents()
        before = sqlite3.connect(path).execute("SELECT * FROM intents ORDER BY scope, scope_id, key").fetchall()
        for _ in range(2):                                          # migrated once; the second open changes nothing
            await (await Store.open(path)).close()
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT * FROM intents ORDER BY scope, scope_id, key").fetchall(), before)
        self.assertIsNone(db._structure_difference(conn))
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'intents%' AND type = 'table'")
                         .fetchall(), [("intents",)])
        conn.execute("INSERT INTO intents VALUES ('pool', 'claude:acct-2', 'paid', 'always', NULL, NULL, 'x')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO intents VALUES ('pool', 'claude:acct-3', 'paid', 'sometimes', NULL, NULL, 'x')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO intents VALUES ('chat', 'c', 'run', 'always', NULL, NULL, 'x')")

    async def test_a_store_at_5_starts_each_tasks_report_history_with_its_newest_report(self) -> None:
        path = self.older_store(5)
        conn = sqlite3.connect(path)
        chat_id, ts = conn.execute("SELECT chat_id, ts FROM threads ORDER BY ts LIMIT 1").fetchone()
        conn.execute("INSERT INTO tasks VALUES ('task_1', NULL, ?, ?, 'Fix login', 'brief', 'open', 'Half way.', "
                     "'2026-11-12T10:00:00Z', 'founder', 'k1', '2026-11-12T09:00:00Z', '2026-11-12T10:00:00Z')",
                     (chat_id, ts))
        for seq, action, actor in ((1, "create", "cse_coord0000000"), (2, "report", "cse_thread000000")):
            conn.execute("INSERT INTO ledger VALUES (?, '2026-11-12T10:00:00Z', ?, ?, 'task:task_1', 'r', 'p', 's')",
                         (seq, actor, action))
        conn.commit()
        conn.close()
        for _ in range(2):                                          # migrated once; the second open changes nothing
            await (await Store.open(path)).close()
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(conn.execute("SELECT task_id, text, by, at FROM task_reports").fetchall(),
                         [("task_1", "Half way.", "cse_thread000000", "2026-11-12T10:00:00Z")])
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM task_reports")

    async def test_a_migration_to_5_that_fails_midway_leaves_the_store_at_4(self) -> None:
        path = self.store_at_4_with_intents()
        def state() -> tuple:
            conn = sqlite3.connect(path)
            try:
                return (conn.execute("PRAGMA user_version").fetchone()[0],
                        conn.execute("SELECT * FROM intents ORDER BY scope, scope_id, key").fetchall(),
                        conn.execute("SELECT name, sql FROM sqlite_master WHERE name LIKE 'intents%'").fetchall())
            finally:
                conn.close()
        before = state()
        # The rebuild has run on the file itself when its last check fails: all of it is rolled back.
        with patch.object(migrations, "_findings", return_value="a check failed"), self.assertRaises(StoreRefused):
            await Store.open(path)
        self.assertEqual(state(), before)
        self.assertEqual(before[0], 4)
        await (await Store.open(path)).close()                      # the next boot migrates it whole
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual((conn.execute("PRAGMA user_version").fetchone()[0],
                          conn.execute("SELECT count(*) FROM intents").fetchone()[0]), (SCHEMA_VERSION, 3))

    async def test_one_open_or_decided_item_per_subject(self) -> None:
        store = await self.open()
        seq = iter(range(1, 100))

        async def item(state: str, subject: str | None) -> str:
            n = next(seq)
            await store.write(lambda tx: tx.execute(
                "INSERT INTO review_items (id, seq, origin, kind, title, state, created_at, subject) "
                "VALUES (?, ?, 'engine', 'usage', 'Go on past the plan?', ?, 't', ?)",
                (f"rv_{n}", n, state, subject)))
            return f"rv_{n}"

        first = await item("open", "paid:agent_a:acct-1:2026-11-12T18:00:00Z")
        for state in ("open", "decided"):
            with self.subTest(state), self.assertRaises(sqlite3.IntegrityError):
                await item(state, "paid:agent_a:acct-1:2026-11-12T18:00:00Z")
        for state in ("withdrawn", "expired"):
            await item(state, "paid:agent_a:acct-1:2026-11-12T18:00:00Z")
        await item("open", "paid:agent_a:acct-1:2026-11-19T18:00:00Z")      # the next window: a new subject
        await item("open", None)
        await item("open", None)
        await store.write(lambda tx: tx.execute("UPDATE review_items SET state = 'decided' WHERE id = ?", (first,)))
        with self.assertRaises(sqlite3.IntegrityError):
            await item("open", "paid:agent_a:acct-1:2026-11-12T18:00:00Z")      # answered once in its window
        await store.write(lambda tx: tx.execute("UPDATE review_items SET state = 'withdrawn' WHERE id = ?", (first,)))
        await item("open", "paid:agent_a:acct-1:2026-11-12T18:00:00Z")


class SchemaTenTests(_Temp):
    """Schema 10: the saved permission mode, one nullable column of ``intelligence``."""

    async def test_migration_9_to_10_adds_permissions(self) -> None:
        path = SchemaThreeTests.older_store(self, 9)
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO intelligence (scope, scope_id, model, set_by, set_at) "
                     "VALUES ('chat', 'chat_1', 'haiku', 'person', 't')")
        conn.commit()
        conn.close()
        before = row_counts(path)
        await (await Store.open(path)).close()
        after = row_counts(path)
        self.assertEqual({t: after[t] for t in before}, before)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertIsNone(db._structure_difference(conn))
        self.assertEqual(conn.execute("SELECT model, permissions FROM intelligence WHERE scope_id = 'chat_1'")
                         .fetchall(), [("haiku", None)])
        conn.execute("UPDATE intelligence SET permissions = 'skip' WHERE scope_id = 'chat_1'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE intelligence SET permissions = 'bypass' WHERE scope_id = 'chat_1'")


class SchemaElevenTests(_Temp):
    """Schema 11: the workspace coordinator's requests and the threads serving them,
    two new tables after schema 10's column."""

    NEW = ("workspace_requests", "workspace_request_threads")

    async def test_stores_at_9_and_10_migrate_to_11_keeping_every_row(self) -> None:
        for version in (9, 10):
            with self.subTest(version=version):
                path = SchemaThreeTests.older_store(self, version)
                conn = sqlite3.connect(path)
                conn.execute("INSERT INTO intelligence (scope, scope_id, model, set_by, set_at) "
                             "VALUES ('chat', 'chat_1', 'haiku', 'person', 't')")
                conn.commit()
                conn.close()
                before = row_counts(path)
                self.assertFalse(set(self.NEW) & set(before))
                await (await Store.open(path)).close()
                after = row_counts(path)
                self.assertEqual({t: after[t] for t in before}, before)
                self.assertEqual({t: after[t] for t in self.NEW}, dict.fromkeys(self.NEW, 0))
                conn = sqlite3.connect(path)
                self.addCleanup(conn.close)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertIsNone(db._structure_difference(conn))
                self.assertEqual(conn.execute("SELECT model, permissions FROM intelligence "
                                              "WHERE scope_id = 'chat_1'").fetchall(), [("haiku", None)])

    async def test_a_request_takes_only_a_known_state_and_goes_with_its_chat(self) -> None:
        path = SchemaThreeTests.older_store(self, 10)
        await (await Store.open(path)).close()
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON")
        row = "INSERT INTO workspace_requests VALUES (?, 'chat_w0000000000', 'chat_p0000000000', 'm', 'e', ?, NULL, 't', 't')"
        conn.execute(row, ("hop_1", "open"))
        conn.execute("INSERT INTO workspace_request_threads VALUES ('hop_1', 'chat_p0000000000', 'cmsg_1')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(row, ("hop_2", "lost"))
        conn.execute("DELETE FROM workspace_requests WHERE id = 'hop_1'")
        self.assertEqual(conn.execute("SELECT count(*) FROM workspace_request_threads").fetchone(), (0,))


class SchemaTwelveTests(_Temp):
    """Schema 12: ``intelligence.effort`` checked by its shape, not the old five ids."""

    async def test_a_store_at_11_keeps_its_pins_and_then_saves_any_cli_effort_id(self) -> None:
        path = SchemaThreeTests.older_store(self, 11)
        conn = sqlite3.connect(path)
        conn.executemany("INSERT INTO intelligence (scope, scope_id, agent, model, effort, routing, set_by, set_at, "
                         "permissions) VALUES (?, ?, ?, ?, ?, ?, 'person', 't', ?)",
                         [("chat", "chat_1", "a", "haiku", "high", '{"x": 1}', "auto"),
                          ("thread", "chat_1:1", None, None, None, None, None),
                          ("session", "cse_1", "b", "m", "xhigh", None, "skip")])
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):         # the old check: five ids only
            conn.execute("UPDATE intelligence SET effort = 'ultra' WHERE scope_id = 'chat_1'")
        before = conn.execute("SELECT * FROM intelligence ORDER BY scope, scope_id").fetchall()
        conn.close()
        counts = row_counts(path)
        for _ in range(2):                                          # migrated once; the second open changes nothing
            await (await Store.open(path)).close()
        self.assertEqual({t: n for t, n in row_counts(path).items() if t in counts}, counts)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertIsNone(db._structure_difference(conn))
        self.assertEqual(conn.execute("SELECT * FROM intelligence ORDER BY scope, scope_id").fetchall(), before)
        self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE "
                                      "'intelligence%'").fetchall(), [("intelligence",)])
        for effort in ("ultra", "minimal", "none", "x_high-2", "a" * 32):
            conn.execute("UPDATE intelligence SET effort = ? WHERE scope_id = 'chat_1'", (effort,))
        for effort in ("Ultra", "-x", "_x", "", "a b", "a" * 33, "ok!"):
            with self.subTest(effort=effort), self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE intelligence SET effort = ? WHERE scope_id = 'chat_1'", (effort,))


class SchemaThirteenTests(_Temp):
    """Schema 13: Auto + XO is gone; a saved one is Auto, and a thread's Auto or Skip session keeps no denies."""

    SESSIONS = (("cse_a", "thread", "auto_reviewed", ["shell"]), ("cse_b", "job", "bypass", ["edit"]),
                ("cse_c", "thread", "auto", []), ("cse_d", "thread", "accept_edits", ["shell"]),
                ("cse_e", "project_coordinator", "deny_unasked", ["edit"]), ("cse_f", "try", "deny_unasked", ["edit"]))

    async def test_a_store_at_12_loses_auto_xo_and_the_denies_auto_and_skip_never_apply(self) -> None:
        path = SchemaThreeTests.older_store(self, 12)
        conn = sqlite3.connect(path)
        conn.executemany("INSERT INTO intelligence (scope, scope_id, set_by, set_at, permissions) "
                         "VALUES (?, ?, 'person', 't', ?)",
                         [("chat", "chat_1", "auto_xo"), ("thread", "chat_1:1", "skip"), ("session", "cse_1", None)])
        seq = conn.execute("SELECT coalesce(max(seq), 0) FROM sessions").fetchone()[0]
        conn.executemany("INSERT INTO sessions (id, seq, role, preset, agent, spec, status, created_at, updated_at) "
                         "VALUES (?, ?, 'thread', ?, 'x', ?, 'cold', 't', 't')",
                         [(sid, seq + n + 1, preset, json.dumps({"permissions": {"mode": mode}, "tools": {"deny": deny}}))
                          for n, (sid, preset, mode, deny) in enumerate(self.SESSIONS)])
        conn.commit()
        conn.close()
        counts = row_counts(path)
        for _ in range(2):                                          # migrated once; the second open changes nothing
            await (await Store.open(path)).close()
        self.assertEqual({t: n for t, n in row_counts(path).items() if t in counts}, counts)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertIsNone(db._structure_difference(conn))
        self.assertEqual(conn.execute("SELECT scope, permissions FROM intelligence ORDER BY scope").fetchall(),
                         [("chat", "auto"), ("session", None), ("thread", "skip")])
        spec = "SELECT json_extract(spec, '$.permissions.mode'), json_extract(spec, '$.tools.deny') FROM sessions " \
               "WHERE id = ?"
        self.assertEqual([conn.execute(spec, (sid,)).fetchone() for sid, *_ in self.SESSIONS],
                         [("auto", "[]"), ("bypass", "[]"), ("auto", "[]"), ("accept_edits", '["shell"]'),
                          ("deny_unasked", '["edit"]'), ("deny_unasked", '["edit"]')])
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE intelligence SET permissions = 'auto_xo' WHERE scope_id = 'chat_1'")



class SchemaFourteenTests(_Temp):
    """Schema 14: a result's files are made rows (``result``) and a gone file says when (``gone_at``)."""

    async def test_a_store_at_13_keeps_its_made_rows_and_takes_results(self) -> None:
        path = SchemaThreeTests.older_store(self, 13)
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO chats (id, kind, project_pid, created_at) VALUES ('chat_1', 'project', 'p', 't')")
        conn.execute("INSERT INTO made (id, seq, chat_id, kind, source, path, name, created_at, updated_at, pinned_at) "
                     "VALUES ('made_1', 3, 'chat_1', 'file', 'write', '/p/a.md', 'a.md', 't1', 't2', 't3')")
        conn.commit()
        conn.close()
        await (await Store.open(path)).close()
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertIsNone(db._structure_difference(conn))
        self.assertEqual(conn.execute("SELECT source, updated_at, pinned_at, gone_at FROM made").fetchall(),
                         [("write", "t2", "t3", None)])
        conn.execute("UPDATE made SET source = 'result', gone_at = 't4'")
        conn.execute("UPDATE made SET source = 'deploy'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE made SET source = 'guess'")


if __name__ == "__main__":
    unittest.main()
