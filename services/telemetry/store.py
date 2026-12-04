"""telemetry.db: every runtime's usage records, kept once, with the day totals the views read.

One SQLite file (WAL). Rows carry the file they were read from, so a file that is
rewritten, shortened or replaced is read again from its start without touching any
other file's rows. A file that disappears keeps its rows: a CLI deleting old
transcripts must not erase the usage they record.

Copies: forks, resumes and sub-agents copy earlier model calls and messages into
another session's file, with the same ids. Each call or message counts once, in
one session: the one a copy names as its origin when that session has it, else the
session whose own activity (outside the shared records) began first.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from .records import Call, Prompt, Record, Session, Tool, ToolResult, check, micros

DAY_TOOLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS day_tools(
  zone INTEGER, day INTEGER, observed_day INTEGER, session INTEGER, name TEXT, linked INTEGER,
  calls INTEGER, errors INTEGER, first_us INTEGER,
  PRIMARY KEY(zone, day, observed_day, session, name, linked)) WITHOUT ROWID;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS native_project_usage(
  runtime TEXT, project TEXT, native TEXT, payload TEXT NOT NULL,
  PRIMARY KEY(runtime,project,native)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS native_project_seen(
  runtime TEXT, project TEXT, native TEXT, observation BLOB,
  PRIMARY KEY(runtime,project,native,observation)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, runtime TEXT NOT NULL, stamp TEXT NOT NULL,
  cursor INTEGER NOT NULL DEFAULT 0, tail BLOB NOT NULL DEFAULT x'', state TEXT NOT NULL DEFAULT '{}',
  mtime_us INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, runtime TEXT NOT NULL, native TEXT NOT NULL, parent INTEGER,
  project TEXT NOT NULL DEFAULT '', version TEXT, title TEXT, name TEXT,
  first_us INTEGER, last_us INTEGER, UNIQUE(runtime, native));
CREATE INDEX IF NOT EXISTS sessions_parent ON sessions(parent);
CREATE TABLE IF NOT EXISTS calls(
  session INTEGER NOT NULL, id TEXT NOT NULL, file INTEGER NOT NULL, us INTEGER NOT NULL, model TEXT NOT NULL,
  provider TEXT NOT NULL, fresh INTEGER NOT NULL, output INTEGER NOT NULL, cache_read INTEGER NOT NULL,
  cache_write INTEGER NOT NULL, cw5 INTEGER, cw1 INTEGER, cost REAL, stop TEXT, origin TEXT,
  counted INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(session, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS calls_id ON calls(id);
CREATE INDEX IF NOT EXISTS calls_us ON calls(us);
CREATE INDEX IF NOT EXISTS calls_file ON calls(file);
CREATE TABLE IF NOT EXISTS prompts(
  session INTEGER NOT NULL, id TEXT NOT NULL, file INTEGER NOT NULL, us INTEGER NOT NULL,
  counted INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(session, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS prompts_id ON prompts(id);
CREATE INDEX IF NOT EXISTS prompts_us ON prompts(us);
CREATE INDEX IF NOT EXISTS prompts_file ON prompts(file);
CREATE TABLE IF NOT EXISTS tools(
  session INTEGER NOT NULL, id TEXT NOT NULL, file INTEGER NOT NULL, call TEXT, us INTEGER NOT NULL,
  name TEXT NOT NULL, input_size INTEGER NOT NULL, subagent TEXT, error INTEGER NOT NULL,
  PRIMARY KEY(session, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS tools_file ON tools(file);
CREATE TABLE IF NOT EXISTS day_usage(
  zone INTEGER, day INTEGER, session INTEGER, model TEXT, provider TEXT, prompts INTEGER, calls INTEGER,
  fresh INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, cost REAL, priced INTEGER,
  errors INTEGER, first_us INTEGER, last_us INTEGER, PRIMARY KEY(zone, day, session, model, provider)) WITHOUT ROWID;
""" + DAY_TOOLS_SCHEMA + """
CREATE INDEX IF NOT EXISTS day_usage_session ON day_usage(session);
CREATE INDEX IF NOT EXISTS day_tools_session ON day_tools(session);
CREATE TABLE IF NOT EXISTS replies(
  at INTEGER, session INTEGER, asked INTEGER, PRIMARY KEY(at, session)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS replies_session ON replies(session);
CREATE TABLE IF NOT EXISTS session_files(file INTEGER, session INTEGER, PRIMARY KEY(file, session)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""

DERIVED = "5"
_DAY_US = 86_400_000_000


class _CorruptStore(sqlite3.DatabaseError):
    pass


class Store:
    """The database. One writer at a time (a lock); readers use their own connections."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.import_archive = self.path.with_suffix(".argus-history.jsonl.gz")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                self._open_schema()
                break
            except sqlite3.DatabaseError as exc:
                if not self.is_corrupt(exc):
                    raise
            # Preserve the original and its WAL for offline recovery. All workers
            # reopening this damaged inode select the same replacement database.
            st = self.path.stat()
            self.path = self.path.with_name(f"{Path(path).name}.rebuild-{st.st_dev}-{st.st_ino}")
            logging.getLogger(__name__).error("Damaged telemetry store. Rebuilding in %s", self.path)
        self.lock = threading.RLock()
        self._local = threading.local()
        self.dirty: set[int] = set()
        self.refresh_totals()
        self.check_totals()

    @staticmethod
    def is_corrupt(exc):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        return isinstance(exc, _CorruptStore) or code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)

    def _open_schema(self):
        self.db = self._connect()
        try:
            if self.db.execute("pragma quick_check(1)").fetchone() != ("ok",):
                raise _CorruptStore("Telemetry database failed its startup integrity check")
            self.db.executescript(SCHEMA)
            if "owner" not in {r[1] for r in self.db.execute("pragma table_info(tools)")}:
                self.db.execute("alter table tools add column owner integer")
            self.db.execute("create index if not exists tools_owner on tools(owner)")
            self.db.execute("create index if not exists tools_id on tools(id)")
            self.db.execute("create index if not exists tools_call on tools(call)")
        except BaseException:
            self.db.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        try:
            db.execute("pragma journal_mode=wal")
            db.execute("pragma synchronous=normal")
            db.execute("pragma busy_timeout=10000")
            db.execute("pragma cache_size=-4096")
        except BaseException:
            db.close()
            raise
        return db

    def reader(self) -> sqlite3.Connection:
        """A connection for reading on this thread, so views never wait on a write."""
        db = getattr(self._local, "db", None)
        if db is None:
            db = self._local.db = self._connect()
        return db

    # ── sessions ────────────────────────────────────────────────────────────
    def session_row(self, runtime: str, native: str) -> int:
        row = self.db.execute("select id from sessions where runtime=? and native=?", (runtime, native)).fetchone()
        if row:
            return row[0]
        parent = None
        if "/" in native:
            parent = self.session_row(runtime, native.split("/", 1)[0])
        return self.db.execute("insert into sessions(runtime,native,parent) values(?,?,?)",
                               (runtime, native, parent)).lastrowid

    # ── writing a file's records (inside the caller's transaction) ──────────
    def forget_file(self, file_id: int, runtime: str) -> set[int]:
        """Drop every row read from a file (it is being read again from its start).
        Returns the sessions touched."""
        touched = {r[0] for t in ("calls", "prompts", "tools")
                   for r in self.db.execute(f"select distinct session from {t} where file=?", (file_id,))}
        ids = [r[0] for r in self.db.execute("select distinct id from calls where file=?", (file_id,))]
        pids = [r[0] for r in self.db.execute("select distinct id from prompts where file=?", (file_id,))]
        tool_ids = [r[0] for r in self.db.execute("select id from tools where file=?", (file_id,))]
        touched.update(r[0] for r in self.db.execute("select owner from tools where file=? and owner is not null", (file_id,)))
        for t in ("calls", "prompts", "tools"):
            self.db.execute(f"delete from {t} where file=?", (file_id,))
        self._settle(runtime, ids, pids, touched)
        self._settle_tools(runtime, tool_ids, ids, touched)
        for s in touched:       # what's left of each session: its span
            self.db.execute(
                "update sessions set first_us=(select min(us) from (select us from calls where session=?1"
                " union all select us from prompts where session=?1)),last_us=(select max(us) from ("
                "select us from calls where session=?1 union all select us from prompts where session=?1))"
                " where id=?1", (s,))
        self.db.execute("delete from session_files where file=?", (file_id,))
        self.dirty |= touched
        return touched

    def write(self, runtime: str, file_id: int, records: Iterable[Record], *,
              price: Optional[Callable[[Call], Optional[float]]] = None, provider: str = "",
              on_bad: Callable[[str], None] = lambda reason: None) -> set[int]:
        """Store one batch of a file's records. Returns the sessions touched."""
        db = self.db
        call_ids, prompt_ids, tool_ids = set(), set(), set()
        rows: dict[str, int] = {}

        def sid(native: str) -> int:
            s = rows.get(native)
            if s is None:
                s = rows[native] = self.session_row(runtime, native)
            return s

        for n, record in enumerate(records):
            bad = check(record)
            if bad:
                on_bad(bad)
                continue
            s = sid(record.session)
            if isinstance(record, Session):
                db.execute("update sessions set project=coalesce(?,project),version=coalesce(?,version),"
                           "title=coalesce(title,?),name=coalesce(name,?) where id=?",
                           (record.project, record.version, record.title or None, record.name, s))
                continue
            if isinstance(record, ToolResult):
                tool_ids.add(record.id)
                if record.error:
                    db.execute("update tools set error=1 where session=? and id=?", (s, record.id))
                continue
            us = micros(record.at)
            if us is None:
                continue
            if isinstance(record, Prompt):
                key = record.id or f"@{file_id}:{us}:{n}"
                db.execute("insert or ignore into prompts(session,id,file,us) values(?,?,?,?)", (s, key, file_id, us))
                if record.id:
                    prompt_ids.add(key)
                self._seen(s, us)
            elif isinstance(record, Call):
                key = record.id or f"@{file_id}:{us}:{n}"
                old = db.execute("select us,output,model,fresh,cache_read,cache_write,cw5,cw1 from calls"
                                 " where session=? and id=?", (s, key)).fetchone()
                if old:  # the rest of a streamed reply: its first figures stand, its output is the largest
                    if record.output > old[1]:
                        first = Call(session=record.session, at=record.at, model=old[2], fresh=old[3],
                                     output=record.output, cache_read=old[4], cache_write=old[5],
                                     cache_write_5m=old[6], cache_write_1h=old[7], id=record.id, cost=record.cost)
                        db.execute("update calls set output=?,cost=coalesce(?,cost) where session=? and id=?",
                                   (record.output, _priced(first, price), s, key))
                    continue
                cost = _priced(record, price)
                origin = record.origin if record.origin and record.origin != record.session.split("/", 1)[0] else None
                db.execute("insert into calls values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                           (s, key, file_id, us, record.model, record.provider or provider, record.fresh,
                            record.output, record.cache_read, record.cache_write, record.cache_write_5m,
                            record.cache_write_1h, cost, record.stop, origin))
                if record.id:
                    call_ids.add(key)
                self._seen(s, us)
            elif isinstance(record, Tool):
                tool_ids.add(record.id)
                db.execute("insert into tools(session,id,file,call,us,name,input_size,subagent,error) values(?,?,?,?,?,?,?,?,?) on conflict(session,id) do update set "
                           "call=coalesce(excluded.call,call),input_size=max(input_size,excluded.input_size),"
                           "subagent=coalesce(subagent,excluded.subagent),error=max(error,excluded.error)",
                           (s, record.id, file_id, record.call, us, record.name, record.input_size,
                            record.subagent, 1 if record.error else 0))
        affected = set(rows.values())
        self._settle(runtime, call_ids, prompt_ids, affected)
        self._settle_tools(runtime, tool_ids, call_ids, affected)
        db.executemany("insert or ignore into session_files values(?,?)", ((file_id, s) for s in rows.values()))
        self.dirty |= affected
        return affected

    def price_missing(self, runtime) -> None:
        """Fill historical unknown prices once per adapter rate version, including deleted files."""
        if runtime.cost != "estimated":
            return
        revision = runtime.module.PRICING.revision
        key = f"pricing:{runtime.name}"
        if self.get_meta(key) == revision:
            return
        with self.lock:
            self.db.execute("begin immediate")
            try:
                affected = set()
                for sid, native, mid, us, model, fresh, out, cr, cw, w5, w1, old in self.db.execute(
                        "select s.id,s.native,c.id,c.us,c.model,c.fresh,c.output,c.cache_read,c.cache_write,"
                        "c.cw5,c.cw1,c.cost from calls c join sessions s on s.id=c.session "
                        "join files f on f.id=c.file where s.runtime=? and f.runtime=?", (runtime.name, runtime.name)):
                    day = _day(us)
                    cost = runtime.price(Call(native, day, model, fresh, out, cr, cw, w5, w1))
                    if cost != old:
                        self.db.execute("update calls set cost=? where session=? and id=?", (cost, sid, mid))
                        affected.add(sid)
                self.dirty.update(affected)
                self.set_meta(key, revision)
                self.commit()
            except BaseException:
                self.rollback()
                raise

    def _seen(self, s: int, us: int) -> None:
        self.db.execute("update sessions set first_us=min(coalesce(first_us,?1),?1),"
                        "last_us=max(coalesce(last_us,?1),?1) where id=?2", (us, s))

    # ── copies: each call and message counts in one session ─────────────────
    def _settle(self, runtime: str, call_ids: Iterable[str], prompt_ids: Iterable[str], touched: set[int]) -> None:
        for table, ids in (("calls", call_ids), ("prompts", prompt_ids)):
            for key in ids:
                rows = self.db.execute(f"select t.session,s.runtime,s.native,{'t.origin' if table == 'calls' else 'null'},"
                                       f"t.counted from {table} t join sessions s on s.id=t.session"
                                       " where t.id=? and s.runtime=?", (key, runtime)).fetchall()
                if not rows:
                    continue
                keep = self._keeper(table, rows) if len(rows) > 1 else rows[0][0]
                for s, _rt, _native, _origin, counted in rows:
                    want = 1 if s == keep else 0
                    if counted != want:
                        self.db.execute(f"update {table} set counted=? where session=? and id=?", (want, s, key))
                        touched.add(s)

    def _keeper(self, table: str, rows: list) -> int:
        natives = {(rt, native.split("/", 1)[0]): s for s, rt, native, _o, _c in rows if "/" not in native}
        for s, rt, _native, origin, _c in rows:
            if origin and (rt, origin) in natives:
                return natives[(rt, origin)]

        def own_start(s: int) -> tuple:
            first = self.db.execute(
                f"select min(a.us) from {table} a where a.session=? and not exists("
                f"select 1 from {table} b join sessions other on other.id=b.session where b.id=a.id"
                " and b.session<>a.session and other.runtime=(select runtime from sessions where id=?))",
                (s, s)).fetchone()[0]
            parent = self.db.execute("select parent is not null from sessions where id=?", (s,)).fetchone()[0]
            return (first is None, first or 0, parent, s)
        return min((r[0] for r in rows), key=own_start)

    def _settle_tools(self, runtime, tool_ids, call_ids, touched):
        """Keep every source record; attribute each tool ID once to its counted call."""
        ids = set(tool_ids)
        if call_ids:
            ids.update(r[0] for r in self.db.execute(
                "select distinct t.id from tools t join sessions s on s.id=t.session where s.runtime=? "
                "and t.call in (select value from json_each(?))", (runtime, json.dumps(list(call_ids)))))
        if not ids:
            return
        args = runtime, json.dumps(list(ids))
        touched.update(r[0] for r in self.db.execute(
            "select t.owner from tools t indexed by tools_id cross join sessions s on s.id=t.session "
            "where s.runtime=? and t.id in (select value from json_each(?)) and t.owner is not null", args))
        # Lead with tool IDs: leading with runtime instead probes every session for every ID.
        rows = self.db.execute(
            "with ranked as materialized (select t.session source,t.id,coalesce(cs.id,t.session) target,"
            "row_number() over(partition by t.id order by cs.id is null,t.session<>cs.id,t.session) rank "
            "from tools t indexed by tools_id cross join sessions s on s.id=t.session "
            "left join calls c indexed by calls_id on c.id=t.call and c.counted=1 "
            "left join sessions cs on cs.id=c.session and cs.runtime=s.runtime "
            "where s.runtime=? and t.id in (select value from json_each(?))) "
            "update tools set owner=chosen.target from (select source,id,"
            "max(case when rank=1 then target end) target from ranked group by source,id) chosen "
            "where tools.session=chosen.source and tools.id=chosen.id returning owner", args)
        touched.update(r[0] for r in rows if r[0] is not None)

    def commit(self) -> None:
        """Commit what was written, with the totals of every session it touched."""
        self.derive(self.dirty)
        self.db.execute("commit")
        self.dirty.clear()

    def rollback(self) -> None:
        self.db.execute("rollback")
        self.dirty.clear()

    def refresh_totals(self) -> None:
        """Rebuild every session's totals when their form or this machine's zone changed."""
        with self.lock:
            want = f"{DERIVED}:{self.zones()}"
            if self.get_meta("derived") == want:
                return
            self.db.execute("begin immediate")
            try:
                for table in ("daily", "daily_tools", "revisions"):
                    self.db.execute(f"drop table if exists {table}")
                if "observed_day" not in {r[1] for r in self.db.execute("pragma table_info(day_tools)")}:
                    self.db.execute("drop table day_tools")
                    self.db.execute(DAY_TOOLS_SCHEMA)
                    self.db.execute("create index day_tools_session on day_tools(session)")
                for t in ("day_usage", "day_tools", "replies", "session_files"):
                    self.db.execute(f"delete from {t}")
                for (runtime,) in self.db.execute("select distinct runtime from sessions").fetchall():
                    ids = [r[0] for r in self.db.execute("select distinct t.id from tools t join sessions s on s.id=t.session where s.runtime=?", (runtime,))]
                    self._settle_tools(runtime, ids, (), self.dirty)
                self.dirty.update(r[0] for r in self.db.execute("select id from sessions"))
                self.set_meta("derived", want)
                self.commit()
            except BaseException:
                self.rollback()
                raise

    @staticmethod
    def zones() -> list[int]:
        return sorted({0, zone_of(datetime.now().astimezone())})

    def derive(self, sessions: Iterable[int]) -> None:
        """Rebuild these sessions' totals from their rows. Nothing else in XO adds usage up."""
        db = self.db
        for s in sessions:
            db.execute("delete from session_files where session=?", (s,))
            for table in ("calls", "prompts", "tools"):
                db.execute(f"insert or ignore into session_files select distinct file,session from {table} where session=?", (s,))
            for t in ("day_usage", "day_tools", "replies"):
                db.execute(f"delete from {t} where session=?", (s,))
            for z in self.zones():
                day = f"(us+{z * 900_000_000})/{_DAY_US}"
                db.execute(
                    f"insert into day_usage select ?2,{day},?1,model,provider,sum(p),sum(1-p),sum(fresh),sum(output),"
                    "sum(cr),sum(cw),sum(cost),count(cost),sum(bad),min(us),max(us) from ("
                    "select us,model,provider,0 p,fresh,output,cache_read cr,cache_write cw,cost,"
                    "coalesce(stop in ('error','aborted','timeout'),0) bad from calls where session=?1 and counted=1 union all "
                    "select us,'','',1,0,0,0,0,null,0 from prompts where session=?1 and counted=1) group by 2,4,5", (s, z))
                db.execute(
                    f"insert into day_tools select ?2,{day},(observed+{z * 900_000_000})/{_DAY_US},?1,"
                    "name,linked,count(*),sum(error),min(us) from ("
                    "select coalesce(c.us,t.us) us,t.us observed,t.name,(select max(copy.error) from tools copy indexed by tools_id "
                    "cross join sessions cs on cs.id=copy.session where copy.id=t.id and cs.runtime="
                    "(select runtime from sessions where id=?1)) error,c.id is not null linked from tools t left join calls c"
                    " on c.session=t.owner and c.id=t.call and c.counted=1 where t.owner=?1) group by 2,3,5,6", (s, z))
            asked, replies = None, []
            for us, is_call in db.execute("select us,0 from prompts where session=?1 and counted=1 union all"
                                          " select us,1 from calls where session=?1 and counted=1 order by 1,2", (s,)):
                if not is_call:
                    asked = us
                elif asked is not None:
                    replies.append((us, s, asked))
                    asked = None
            db.executemany("insert or replace into replies values(?,?,?)", replies)

    def check_totals(self) -> list[int]:
        """Repair sessions whose stored counts disagree with facts, without changing facts."""
        with self.lock:
            self.db.execute("begin immediate")
            try:
                raw = {row[0]: row[1:] for row in self.db.execute(
                    "select session,sum(p),sum(n),sum(fresh),sum(output),sum(cr),sum(cw),"
                    "count(cost),total(cost) from ("
                    "select session,0 p,1 n,fresh,output,cache_read cr,cache_write cw,cost from calls where counted=1"
                    " union all select session,1,0,0,0,0,0,null from prompts where counted=1) group by session")}
                bad = set()
                for zone in self.zones():
                    kept = {row[0]: row[1:] for row in self.db.execute(
                        "select session,sum(prompts),sum(calls),sum(fresh),sum(output),sum(cache_read),"
                        "sum(cache_write),sum(priced),total(cost) "
                        "from day_usage where zone=? group by session", (zone,))}
                    for s in raw.keys() | kept.keys():
                        a, b = raw.get(s), kept.get(s)
                        if a is None or b is None or a[:-1] != b[:-1] or abs(a[-1] - b[-1]) > 1e-6:
                            bad.add(s)
                self.dirty.update(bad)
                self.set_meta("totals_checked", datetime.now(timezone.utc).isoformat())
                if bad:
                    logging.getLogger(__name__).warning("Repaired telemetry totals for %d sessions", len(bad))
                self.commit()
                return sorted(bad)
            except BaseException:
                self.rollback()
                raise

    # ── switch-over bookkeeping ─────────────────────────────────────────────
    def get_meta(self, key: str) -> Optional[str]:
        row = self.db.execute("select value from meta where key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("insert or replace into meta values(?,?)", (key, value))


def zone_of(moment: datetime) -> int:
    return int(moment.utcoffset().total_seconds()) // 900


def _day(us: int) -> str:
    return datetime.fromtimestamp(us / 1_000_000, timezone.utc).strftime("%Y-%m-%d")


def _priced(record: Call, price) -> Optional[float]:
    """What a call cost: what the runtime reported, else its estimate, else unknown."""
    if record.cost is not None:
        return record.cost
    if price is None:
        return None
    try:
        return price(record)
    except Exception:
        return None
