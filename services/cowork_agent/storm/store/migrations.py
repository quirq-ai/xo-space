"""Bringing an older store to this build's schema, in place (ch 08 §2).

``STEPS[n]`` is the SQL that takes a store at schema ``n - 1`` to ``n``. A
store older than ``SCHEMA_VERSION`` is first migrated in memory: its own
tables are copied (their SQL, no rows) into an empty database, every step
runs there, and the result must be exactly this build's structure. Only
then do the steps run on the file, in one transaction with the new
``user_version``, so a store is either migrated whole or left as it was. A
store whose tables a step doesn't expect is refused unchanged.

The rehearsal has no rows, so it can't see a step that fails on the data a
real store holds (a constraint its rows break). The run on the file is
therefore checked too, before its COMMIT: ``verify`` compares the migrated
structure (tables, columns, CHECK constraints, indexes, foreign keys, views
and triggers) with this build's, ``PRAGMA foreign_key_check`` finds rows a
step left pointing nowhere, and ``PRAGMA quick_check`` finds a damaged file.
Anything that fails, a difference, or a single finding rolls the whole of
it back: the file is then exactly as it was before.

A step adds tables, indexes, triggers and columns (ALTER TABLE puts a
column last, so ``schema.sql`` lists it last in its table too), and may
drop a column with ALTER TABLE ... DROP COLUMN. SQLite drops only a column
nothing else names (no index, foreign key, view, trigger, generated column
or other CHECK); the column's own CHECK goes with it. A CHECK constraint
changes only by rebuilding its table (v5's ``intents``): the old table is
renamed aside, the new one made exactly as ``schema.sql`` writes it, every
row copied across and the old one dropped, all in the same transaction, so
the rebuilt table's rows are checked by its new constraints before COMMIT.
Only a table no index, trigger, view or foreign key names is rebuilt this
way. Rows stay as a person or an agent wrote them, but for a dropped
column's values.
"""

from __future__ import annotations

import sqlite3
from typing import Callable

#: The SQL each schema version adds to the one before it.
STEPS: dict[int, str] = {
    2: """
ALTER TABLE threads ADD COLUMN summary TEXT CHECK (summary IS NULL OR length(summary) <= 90);
ALTER TABLE threads ADD COLUMN summary_at TEXT;

CREATE TABLE thread_git (
    chat_id       TEXT NOT NULL,
    thread_ts     TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (json_valid(state)),
    checked_at    TEXT NOT NULL,
    pr_checked_at TEXT,
    PRIMARY KEY (chat_id, thread_ts),
    FOREIGN KEY (chat_id, thread_ts) REFERENCES threads (chat_id, ts) ON DELETE CASCADE
);

CREATE TABLE chat_seen (
    chat_id  TEXT PRIMARY KEY REFERENCES chats (id) ON DELETE CASCADE,
    seen_at  TEXT NOT NULL,
    seen_seq INTEGER NOT NULL
);

CREATE TABLE made (
    id         TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    chat_id    TEXT NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    thread_ts  TEXT,
    message_id TEXT,
    turn_id    TEXT,
    kind       TEXT NOT NULL CHECK (kind IN ('file', 'image', 'link', 'branch')),
    source     TEXT NOT NULL CHECK (source IN ('share', 'write', 'reply', 'branch')),
    path       TEXT,
    url        TEXT,
    name       TEXT NOT NULL,
    title      TEXT,
    mime       TEXT,
    bytes      INTEGER,
    copy_path  TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    pinned_at  TEXT,
    CHECK ((kind = 'link') = (url IS NOT NULL)),
    CHECK (kind NOT IN ('file', 'image') OR path IS NOT NULL)
);
CREATE INDEX made_by_chat ON made (chat_id, updated_at);
""",
    3: """
ALTER TABLE review_items ADD COLUMN subject TEXT;
CREATE UNIQUE INDEX review_one_per_subject ON review_items (subject)
    WHERE subject IS NOT NULL AND state IN ('open', 'decided');

CREATE TABLE intents (
    scope    TEXT NOT NULL CHECK (scope IN ('space', 'chat', 'coordinator', 'thread', 'session', 'pool')),
    scope_id TEXT NOT NULL,
    key      TEXT NOT NULL CHECK (key IN ('run', 'paid')),
    value    TEXT NOT NULL,
    until    TEXT,
    cites    TEXT,
    set_at   TEXT NOT NULL,
    PRIMARY KEY (scope, scope_id, key),
    CHECK ((scope = 'space') = (scope_id = '')),
    CHECK (key <> 'run' OR (value IN ('stopped', 'paused') AND scope <> 'pool')),
    CHECK (key <> 'paid' OR (value IN ('never', 'ask') AND scope IN ('space', 'pool')))
);

CREATE TABLE ledger (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    record      TEXT NOT NULL,
    row_sha256  TEXT NOT NULL,
    prev_sha256 TEXT NOT NULL,
    sha256      TEXT NOT NULL
);
CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger
BEGIN
    SELECT RAISE(ABORT, 'the ledger is append-only: an entry is never changed');
END;
CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger
BEGIN
    SELECT RAISE(ABORT, 'the ledger is append-only: an entry is never removed');
END;

CREATE TABLE goals (
    id           TEXT PRIMARY KEY,
    chat_id      TEXT NOT NULL REFERENCES chats (id),
    cites        TEXT NOT NULL,
    title        TEXT NOT NULL,
    ends_at      TEXT NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('active', 'paused', 'stalled', 'done', 'failed', 'cancelled',
                                                'expired')),
    state_reason TEXT,
    asked_by     TEXT NOT NULL CHECK (asked_by = 'founder' OR asked_by GLOB 'cse_*'),
    request_key  TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX goals_by_chat ON goals (chat_id, state);

CREATE TABLE tasks (
    id           TEXT PRIMARY KEY,
    goal_id      TEXT REFERENCES goals (id),
    chat_id      TEXT NOT NULL,
    thread_ts    TEXT NOT NULL,
    title        TEXT NOT NULL,
    instructions TEXT NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('open', 'done', 'failed', 'stopped', 'cancelled')),
    last_report  TEXT,
    reported_at  TEXT,
    asked_by     TEXT NOT NULL CHECK (asked_by = 'founder' OR asked_by GLOB 'cse_*'),
    request_key  TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    FOREIGN KEY (chat_id, thread_ts) REFERENCES threads (chat_id, ts)
);
CREATE UNIQUE INDEX tasks_one_per_thread ON tasks (chat_id, thread_ts);

CREATE TABLE results (
    id           TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL REFERENCES tasks (id),
    submitted_by TEXT NOT NULL CHECK (submitted_by GLOB 'cse_*'),
    agent        TEXT NOT NULL,
    model        TEXT NOT NULL,
    summary      TEXT NOT NULL,
    artifacts    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(artifacts)),
    cost_usd     REAL,
    request_key  TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL
);
CREATE INDEX results_by_task ON results (task_id, created_at);

-- A pool is computed from the space advisory's facts, the founder's intent and the clock:
-- the engine's own copy of its windows and the old "continue until" go.
ALTER TABLE pools DROP COLUMN snapshot;
ALTER TABLE pools DROP COLUMN paid_continue_until;
""",
    4: """
-- Thread state is derived from work records; explicit resolution keeps its timestamp.
UPDATE threads SET resolved_at = coalesce(resolved_at, updated_at) WHERE state = 'resolved';
ALTER TABLE threads DROP COLUMN state;

-- Why a session was retired (W7); one retired before this build says legacy.
ALTER TABLE sessions ADD COLUMN retired_reason TEXT CHECK (retired_reason IN ('context_full', 'upgrade',
    'agent_switch', 'project_removed', 'legacy'));
UPDATE sessions SET retired_reason = 'legacy' WHERE retired_at IS NOT NULL;

CREATE TABLE timers (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('at', 'every', 'on')),
    chat_id      TEXT NOT NULL REFERENCES chats (id),
    role         TEXT NOT NULL CHECK (role IN ('workspace-coordinator', 'project-coordinator', 'thread')),
    thread_ts    TEXT,
    due_at       TEXT,
    every_s      INTEGER CHECK (every_s IS NULL OR every_s > 0),
    event        TEXT,
    note         TEXT NOT NULL,
    job          TEXT CHECK (job IS NULL OR json_valid(job)),
    goal_id      TEXT REFERENCES goals (id),
    task_id      TEXT REFERENCES tasks (id),
    state        TEXT NOT NULL CHECK (state IN ('armed', 'fired', 'cancelled', 'expired')),
    state_reason TEXT,
    fired        TEXT CHECK (fired IS NULL OR json_valid(fired)),
    asked_by     TEXT NOT NULL CHECK (asked_by = 'founder' OR asked_by GLOB 'cse_*'),
    approved_by  TEXT,
    request_key  TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    CHECK ((kind = 'on') = (event IS NOT NULL)),
    CHECK ((kind = 'every') = (every_s IS NOT NULL)),
    CHECK ((job IS NOT NULL) = (approved_by IS NOT NULL)),
    CHECK (job IS NOT NULL OR (kind <> 'every' AND (kind = 'on' OR due_at IS NOT NULL))),
    CHECK (CASE WHEN job IS NOT NULL THEN role = 'thread' AND thread_ts IS NULL
                ELSE (role = 'thread') = (thread_ts IS NOT NULL) END)
);
CREATE INDEX timers_due ON timers (due_at) WHERE state = 'armed';
CREATE INDEX timers_by_place ON timers (chat_id, role, thread_ts, state);
CREATE INDEX timers_on_event ON timers (event) WHERE state = 'armed';

CREATE TABLE leases (
    id                 TEXT PRIMARY KEY,
    resource           TEXT NOT NULL,
    holder_session     TEXT NOT NULL REFERENCES sessions (id),
    holder_pid         INTEGER,
    holder_start_ticks INTEGER,
    task_id            TEXT REFERENCES tasks (id),
    acquired_at        TEXT NOT NULL,
    expires_at         TEXT,
    released_at        TEXT,
    released_why       TEXT,
    CHECK ((holder_pid IS NULL) = (holder_start_ticks IS NULL)),
    CHECK ((released_at IS NULL) = (released_why IS NULL))
);
CREATE UNIQUE INDEX leases_one_holder ON leases (resource) WHERE released_at IS NULL;
CREATE INDEX leases_by_holder ON leases (holder_session) WHERE released_at IS NULL;

""",
    5: """
ALTER TABLE intents RENAME TO intents_v4;
CREATE TABLE intents (
    scope    TEXT NOT NULL CHECK (scope IN ('space', 'chat', 'coordinator', 'thread', 'session', 'pool')),
    scope_id TEXT NOT NULL,
    key      TEXT NOT NULL CHECK (key IN ('run', 'paid')),
    value    TEXT NOT NULL,
    until    TEXT,
    cites    TEXT,
    set_at   TEXT NOT NULL,
    PRIMARY KEY (scope, scope_id, key),
    CHECK ((scope = 'space') = (scope_id = '')),
    CHECK (key <> 'run' OR (value IN ('stopped', 'paused') AND scope <> 'pool')),
    CHECK (key <> 'paid' OR (value IN ('never', 'ask', 'always') AND scope IN ('space', 'pool')))
);
INSERT INTO intents (scope, scope_id, key, value, until, cites, set_at)
    SELECT scope, scope_id, key, value, until, cites, set_at FROM intents_v4;
DROP TABLE intents_v4;
""",
    # Every task report kept, not only the newest: the history starts with each
    # task's newest report, the one earlier stores kept (its reporter from the
    # task's last ledger entry for a report).
    6: """
-- Every report a task's thread made (v6): the task's history as reported,
-- oldest first. `tasks.last_report` keeps the newest for cheap reads; the
-- ledger's `verify` checks the two agree. A report the same as the one before
-- it isn't kept twice. Kept as long as its task, like results: never edited,
-- never removed.
CREATE TABLE task_reports (
    seq     INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks (id),
    text    TEXT NOT NULL,                     -- as reported, redacted
    by      TEXT NOT NULL,                     -- the session that reported (cse_…)
    at      TEXT NOT NULL
);
CREATE INDEX task_reports_by_task ON task_reports (task_id, seq);
CREATE TRIGGER task_reports_no_update BEFORE UPDATE ON task_reports
BEGIN
    SELECT RAISE(ABORT, 'task reports are append-only: a report is never changed');
END;
CREATE TRIGGER task_reports_no_delete BEFORE DELETE ON task_reports
BEGIN
    SELECT RAISE(ABORT, 'task reports are append-only: a report is never removed');
END;
INSERT INTO task_reports (task_id, text, by, at)
    SELECT t.id, t.last_report,
           coalesce((SELECT l.actor FROM ledger l WHERE l.record = 'task:' || t.id AND l.action = 'report'
                     ORDER BY l.seq DESC LIMIT 1), 'unknown'),
           coalesce(t.reported_at, t.updated_at)
    FROM tasks t WHERE t.last_report IS NOT NULL ORDER BY t.reported_at, t.id;
""",
    # The person deletes a thread (chats/deletion.py): soft first, undoable for
    # seconds, then purged to a content-free row the records still name.
    7: """
ALTER TABLE threads ADD COLUMN deleted_at TEXT;
ALTER TABLE threads ADD COLUMN purged_at TEXT;
-- The deleted threads the purge has still to empty (v7).
CREATE INDEX threads_to_purge ON threads (deleted_at) WHERE deleted_at IS NOT NULL AND purged_at IS NULL;
""",
    # A thread's worktree state is kept with its branch's (worktrees/tracking.py),
    # so the listing reads it instead of running git: the first paths of each
    # kind it would lose, beside the counts in `state` (kept out of the event).
    8: """
ALTER TABLE thread_git ADD COLUMN tree_detail TEXT CHECK (tree_detail IS NULL OR json_valid(tree_detail));
""",
    # One type in one chat or one session: the chat and session indexes walk
    # every event of it to test each row's type (a large chat's keeper check
    # and thread list read hundreds of MB).
    9: """
CREATE INDEX events_by_chat_type ON events (chat_id, type, seq);
CREATE INDEX events_by_session_type ON events (session_id, type, seq);
""",
    # The saved permission mode: a chat's, or a thread's own; NULL is the
    # project's for a thread and Auto for a chat.
    10: """
ALTER TABLE intelligence ADD COLUMN permissions TEXT CHECK (permissions IS NULL OR permissions IN ('auto', 'auto_xo', 'skip'));
""",
    # The owner's requests the workspace coordinator handed to projects, and
    # the threads that serve them (chats/requests.py).
    11: """
CREATE TABLE workspace_requests (
    id             TEXT PRIMARY KEY,          -- the forward hop that carried it
    workspace_chat TEXT NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    project_chat   TEXT NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    message_id     TEXT NOT NULL,             -- the owner's message in the workspace chat
    excerpt        TEXT NOT NULL,             -- its first words, redacted: outlives a deleted copy
    state          TEXT NOT NULL CHECK (state IN ('open', 'answered', 'done', 'stopped', 'failed', 'cancelled')),
    outcome        TEXT,                      -- the last outcome XO told the workspace coordinator
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX workspace_requests_by_chat ON workspace_requests (workspace_chat, state, updated_at);
CREATE TABLE workspace_request_threads (
    request_id TEXT NOT NULL REFERENCES workspace_requests (id) ON DELETE CASCADE,
    chat_id    TEXT NOT NULL,
    thread_ts  TEXT NOT NULL,
    PRIMARY KEY (request_id, chat_id, thread_ts)
);
CREATE INDEX workspace_request_threads_by_thread ON workspace_request_threads (chat_id, thread_ts);
""",
    # An effort is the CLI's own id (EFFORT_ID_PATTERN, EFFORT_ID_MAX), not one of five.
    12: """
ALTER TABLE intelligence RENAME TO intelligence_v11;
CREATE TABLE intelligence (
    scope    TEXT NOT NULL CHECK (scope IN ('chat', 'thread', 'session')),
    scope_id TEXT NOT NULL,
    agent    TEXT,
    model    TEXT,
    effort   TEXT CHECK (effort IS NULL OR (length(effort) BETWEEN 1 AND 32 AND effort GLOB '[a-z0-9]*'
                                         AND effort NOT GLOB '*[^a-z0-9_-]*')),
    routing  TEXT CHECK (routing IS NULL OR json_valid(routing)),
    set_by   TEXT NOT NULL,
    set_at   TEXT NOT NULL,
    permissions TEXT CHECK (permissions IS NULL OR permissions IN ('auto', 'auto_xo', 'skip')),
    PRIMARY KEY (scope, scope_id)
);
INSERT INTO intelligence (scope, scope_id, agent, model, effort, routing, set_by, set_at, permissions)
    SELECT scope, scope_id, agent, model, effort, routing, set_by, set_at, permissions FROM intelligence_v11;
DROP TABLE intelligence_v11;
""",
    # Convert Auto + XO to Auto and clear host denies where the CLI decides permissions.
    13: """
ALTER TABLE intelligence RENAME TO intelligence_v12;
CREATE TABLE intelligence (
    scope    TEXT NOT NULL CHECK (scope IN ('chat', 'thread', 'session')),
    scope_id TEXT NOT NULL,
    agent    TEXT,
    model    TEXT,
    effort   TEXT CHECK (effort IS NULL OR (length(effort) BETWEEN 1 AND 32 AND effort GLOB '[a-z0-9]*'
                                         AND effort NOT GLOB '*[^a-z0-9_-]*')),
    routing  TEXT CHECK (routing IS NULL OR json_valid(routing)),
    set_by   TEXT NOT NULL,
    set_at   TEXT NOT NULL,
    permissions TEXT CHECK (permissions IS NULL OR permissions IN ('auto', 'skip')),
    PRIMARY KEY (scope, scope_id)
);
INSERT INTO intelligence (scope, scope_id, agent, model, effort, routing, set_by, set_at, permissions)
    SELECT scope, scope_id, agent, model, effort, routing, set_by, set_at,
           CASE permissions WHEN 'auto_xo' THEN 'auto' ELSE permissions END FROM intelligence_v12;
DROP TABLE intelligence_v12;
UPDATE sessions SET spec = json_set(spec, '$.permissions.mode', 'auto')
    WHERE json_extract(spec, '$.permissions.mode') = 'auto_reviewed';
UPDATE sessions SET spec = json_set(spec, '$.tools.deny', json('[]'))
    WHERE preset IN ('thread', 'job') AND json_extract(spec, '$.permissions.mode') IN ('auto', 'bypass');
""",
    # Artifacts are what a thread hands over: a result's files and links are made rows (``result``), so is a
    # deployed app's address (``deploy``), and a
    # file found gone says when (``gone_at``). A CHECK changes only by a rebuild; its index goes with it.
    14: """
DROP INDEX made_by_chat;
ALTER TABLE made RENAME TO made_v13;
CREATE TABLE made (
    id         TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    chat_id    TEXT NOT NULL REFERENCES chats (id) ON DELETE CASCADE,
    thread_ts  TEXT,
    message_id TEXT,
    turn_id    TEXT,
    kind       TEXT NOT NULL CHECK (kind IN ('file', 'image', 'link', 'branch')),
    source     TEXT NOT NULL CHECK (source IN ('share', 'result', 'deploy', 'write', 'reply', 'branch')),
    path       TEXT,
    url        TEXT,
    name       TEXT NOT NULL,
    title      TEXT,
    mime       TEXT,
    bytes      INTEGER,
    copy_path  TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    pinned_at  TEXT,
    gone_at    TEXT,
    CHECK ((kind = 'link') = (url IS NOT NULL)),
    CHECK (kind NOT IN ('file', 'image') OR path IS NOT NULL)
);
INSERT INTO made (id, seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, bytes,
                  copy_path, created_at, updated_at, pinned_at)
    SELECT id, seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, bytes,
           copy_path, created_at, updated_at, pinned_at FROM made_v13;
DROP TABLE made_v13;
CREATE INDEX made_by_chat ON made (chat_id, updated_at);
""",
}


def steps_from(version: int, target: int) -> list[str]:
    """The steps that take a store at ``version`` to ``target``; a missing
    step is a ``KeyError`` (a build that can't migrate that store)."""
    return [STEPS[n] for n in range(version + 1, target + 1)]


def rehearse(conn: sqlite3.Connection, version: int, target: int) -> sqlite3.Connection:
    """An in-memory database with ``conn``'s tables and indexes (no rows),
    migrated to ``target``. Raises ``sqlite3.Error`` when a step doesn't
    apply to them, ``KeyError`` when a step is missing. The caller closes it."""
    mem = sqlite3.connect(":memory:")
    try:
        for (sql,) in conn.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, rowid"):
            mem.execute(sql)
        for step in steps_from(version, target):
            mem.executescript(step)
    except BaseException:
        mem.close()
        raise
    return mem


class MigrationMismatch(Exception):
    """The steps ran, but the store they made isn't this build's (``verify``
    said how); everything was rolled back."""


def migrate(conn: sqlite3.Connection, version: int, target: int,
            verify: Callable[[sqlite3.Connection], str | None] | None = None) -> None:
    """Run the steps on the store, check the result (``verify``: None when
    as expected, else what differs; then the store's own checks), and set
    the new ``user_version``, all in one transaction: a step that fails on
    the store's own rows, or anything a check finds, leaves the file as it
    was. (``executescript`` commits what was open first; the connection is
    in autocommit mode, so nothing is, and the script leaves its own
    ``BEGIN`` open for the checks.)"""
    body = "\n".join(steps_from(version, target))
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{body}\n")
        if verify is not None and (why := verify(conn)):
            raise MigrationMismatch(why)
        if why := _findings(conn):
            raise MigrationMismatch(why)
        conn.execute(f"PRAGMA user_version = {target}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:         # a step or a check failed: the store stays as it was
            conn.execute("ROLLBACK")
        raise


def _findings(conn: sqlite3.Connection) -> str | None:
    """What ``PRAGMA foreign_key_check`` and ``PRAGMA quick_check`` find in
    the store as ``conn`` sees it (the open transaction's changes included),
    in words; None when both find nothing. ``quick_check`` is the integrity
    check less its index-to-table cross-check: one pass over the file, and
    it runs only when a migration does."""
    broken: dict[tuple[str, str], int] = {}
    for table, _rowid, parent, _key in conn.execute("PRAGMA foreign_key_check"):
        broken[(table, parent)] = broken.get((table, parent), 0) + 1
    if broken:
        return "rows point at rows that aren't there: " + "; ".join(
            f"{count} in {table} (to {parent})" for (table, parent), count in sorted(broken.items()))
    problems = [row[0] for row in conn.execute("PRAGMA quick_check(5)")]     # the first five are enough to act on
    if problems != ["ok"]:
        return "SQLite's integrity check found: " + "; ".join(problems)
    return None
