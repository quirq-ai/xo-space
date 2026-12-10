"""Reading what changed: every runtime's files, through its own reader, into the store.

A file is opened only when its stamp (device, inode, size, mtime, ctime, or what its
runtime's ``stamp(path)`` says) changed.
``lines`` runtimes are read from where the last read stopped; only complete lines are
handed over (a line still being written waits for the next read). A file that was
rewritten, shortened or replaced (its last read bytes no longer where they were) is
read again from its start. Each batch and the place it ends are committed together,
so a crash resumes where the last commit left off. ``whole`` runtimes' files are
read again in full when they change, their earlier rows replaced in one transaction.
``keyed`` runtimes' stores are asked which sources changed, and only those are read again.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Iterable

from .records import Record
from .runtimes import Runtime, file_stamp
from .store import Store

logger = logging.getLogger(__name__)

TAIL = 1024                         # bytes before the read position that must not change
BATCH = 16 * 1024 * 1024            # commit at least this often while reading a large file
KEYED = "keyed:"                    # a keyed store's stamp starts so, so a read in another mode is never taken for one


class Reader:
    """Runs each runtime's reader over its changed files."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.stats = {"files_read": 0, "bytes_read": 0, "restarts": 0, "failed": 0}
        self._reported: dict[str, str] = {}
        self.incomplete: set[str] = set()
        self.failed_files: tuple[tuple[str, str], ...] = ()

    def refresh(self, runtimes: Iterable[Runtime]) -> int:
        """Read every changed file of every runtime the service reads. Returns files read.
        A runtime whose ``discover`` fails, or a file its reader fails on, is logged and
        skipped: the others are still read."""
        changed = 0
        failures = []
        incomplete: set[str] = set()
        for rt in runtimes:
            if not rt.served:
                continue
            try:
                paths = list(rt.module.discover())
            except Exception as exc:
                incomplete.add(rt.name)
                self._report(rt.name, f"discover failed: {type(exc).__name__}: {exc}")
                continue
            with self.store.lock:
                known = {p: (i, stamp) for p, i, stamp in
                         self.store.db.execute("select path,id,stamp from files where runtime=?", (rt.name,))}
            # A whole or keyed store's adapter can identify the same conversation after a home move.
            identity = getattr(rt.module, "source_identity", None)
            obsolete = {}
            if rt.read != "lines" and identity:
                own = tuple(f"{p}#" for p in paths) if rt.read == "keyed" else ()     # a store still read: its sources
                for old_path in known.keys() - set(paths):
                    if not old_path.startswith(own):
                        obsolete.setdefault(identity(old_path), []).append(known[old_path][0])
            for path in paths:
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    incomplete.add(rt.name)
                    failures.append((rt.name, path))
                    self._report(f"{rt.name}:{path}", f"stat failed: {exc}")
                    continue
                old = known.get(path)
                try:
                    stamp = (KEYED if rt.read == "keyed" else "") + rt.stamp(path, st)
                    replaced = obsolete.get(identity(path), ()) if obsolete else ()
                    if old and old[1] == stamp and not replaced:
                        continue
                    with self.store.lock:
                        self._read(rt, path, stamp, replaced)
                    changed += 1
                except Exception as exc:
                    if self.store.is_corrupt(exc):
                        raise
                    incomplete.add(rt.name)
                    failures.append((rt.name, path))
                    self.stats["failed"] += 1
                    self._report(f"{rt.name}:{path}", f"{type(exc).__name__}: {exc}")
        self.failed_files = tuple(failures)
        self.incomplete = incomplete
        return changed

    def _report(self, key: str, reason: str) -> None:
        if self._reported.get(key) != reason:
            self._reported[key] = reason
            logger.warning("usage: %s: %s", key, reason)

    def _file(self, rt: Runtime, path: str) -> tuple:
        db = self.store.db
        row = db.execute("select id,stamp,cursor,tail,state from files where path=?", (path,)).fetchone()
        if row is None:
            fid = db.execute("insert into files(path,runtime,stamp) values(?,?,'')", (path, rt.name)).lastrowid
            row = (fid, "", 0, b"", "{}")
        return row

    def _write(self, rt: Runtime, fid: int, records: Iterable[Record], path: str) -> None:
        self.store.write(rt.name, fid, records, price=rt.price if rt.cost == "estimated" else None,
                         provider=rt.provider, on_bad=lambda why: self._report(f"{rt.name}:{path}", f"record left out: {why}"))

    def _read(self, rt: Runtime, path: str, stamp: str, replaced=()) -> None:
        db = self.store.db
        if rt.read == "keyed":
            return self._read_keyed(rt, path, stamp, replaced)
        if rt.read == "whole":
            st = os.stat(path)
            records = list(rt.module.read_whole(path))      # read before the transaction: no lock held on errors
            db.execute("begin immediate")
            try:
                self._drop(rt, replaced)
                fid = self._file(rt, path)[0]
                self.store.forget_file(fid, rt.name)
                self._write(rt, fid, records, path)
                db.execute("update files set stamp=?,mtime_us=? where id=?", (stamp, st.st_mtime_ns // 1000, fid))
                self.store.commit()
            except BaseException:
                self.store.rollback()
                raise
            self.stats["files_read"] += 1
            return

        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            db.execute("begin immediate")
            try:
                fid, was, cursor, tail, state = self._file(rt, path)
                self.store.commit()
            except BaseException:
                self.store.rollback()
                raise
            state = json.loads(state or "{}")
            restart = False
            if cursor:
                dev, ino, _size = (was.split(":") + ["", "", ""])[:3]
                fh.seek(max(0, cursor - TAIL))
                same = (dev, ino) == (str(st.st_dev), str(st.st_ino)) and st.st_size >= cursor
                if not (same and fh.read(min(TAIL, cursor)) == tail):
                    cursor, state, restart = 0, {}, True
                    self.stats["restarts"] += 1
            self.stats["files_read"] += 1
            end = st.st_size
            while True:
                fh.seek(cursor)
                lines, size = [], 0
                while size < BATCH and cursor + size < end:
                    raw = fh.readline()
                    if not raw.endswith(b"\n"):
                        break                       # a line still being written: next time
                    lines.append(raw)
                    size += len(raw)
                self.stats["bytes_read"] += size
                new = cursor + size
                fh.seek(max(0, new - TAIL))
                new_tail = fh.read(min(TAIL, new))
                done = new >= end or size < BATCH
                records = list(rt.module.read_lines(path, lines, state)) if lines else []
                db.execute("begin immediate")
                try:
                    if restart:
                        self.store.forget_file(fid, rt.name)
                        restart = False
                    if records:
                        self._write(rt, fid, records, path)
                    # only the last batch records the file's real stamp: a crash midway resumes here
                    keep = file_stamp(st) if done else f"{st.st_dev}:{st.st_ino}:{new}:0:0"
                    db.execute("update files set stamp=?,cursor=?,tail=?,state=?,mtime_us=? where id=?",
                               (keep, new, new_tail, json.dumps(state), st.st_mtime_ns // 1000, fid))
                    self.store.commit()
                except BaseException:
                    self.store.rollback()
                    raise
                cursor = new
                if done:
                    return

    def _read_keyed(self, rt: Runtime, path: str, stamp: str, replaced=()) -> None:
        db, prefix = self.store.db, f"{path}#"
        row = db.execute("select id,stamp from files where path=?", (path,)).fetchone()
        # rows read in another mode or at the store's old path go in one transaction with every source
        earlier = row[0] if row and not row[1].startswith(KEYED) else None
        whole = earlier is not None or bool(replaced)
        known = {p: s for p, s in db.execute("select path,stamp from files where runtime=?", (rt.name,))
                 if p.startswith(prefix)}
        changed = [(key, str(version)) for key, version in rt.module.sources(path).items()
                   if whole or known.get(prefix + key) != str(version)]
        if whole:
            self._replace(rt, path, [(key, version, rt.module.read_source(path, key)) for key, version in changed],
                          earlier=earlier, replaced=replaced, stamp=stamp)
            return
        for key, version in changed:
            self._replace(rt, path, [(key, version, rt.module.read_source(path, key))])
        self._replace(rt, path, [], stamp=stamp)

    def _replace(self, rt: Runtime, path: str, sources, *, earlier=None, replaced=(), stamp=None) -> None:
        db, mtime_us = self.store.db, os.stat(path).st_mtime_ns // 1000
        sources = [(key, version, list(records)) for key, version, records in sources if records is not None]
        db.execute("begin immediate")
        try:
            if earlier is not None:
                self.store.forget_file(earlier, rt.name)
            self._drop(rt, replaced)
            for key, version, records in sources:
                fid = self._file(rt, f"{path}#{key}")[0]
                self.store.forget_file(fid, rt.name)
                self._write(rt, fid, records, path)
                db.execute("update files set stamp=?,mtime_us=? where id=?", (version, mtime_us, fid))
            if stamp is not None:
                db.execute("update files set stamp=?,mtime_us=? where id=?", (stamp, mtime_us, self._file(rt, path)[0]))
            self.store.commit()
        except BaseException:
            self.store.rollback()
            raise
        self.stats["files_read"] += len(sources)

    def _drop(self, rt: Runtime, ids) -> None:
        for fid in ids:
            self.store.forget_file(fid, rt.name)
            self.store.db.execute("delete from files where id=?", (fid,))
