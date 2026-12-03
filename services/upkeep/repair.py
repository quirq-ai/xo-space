"""Put logs back in shape, one file at a time, in a process of its own (``python -m services.upkeep.repair``).

Every replacement is proved first: the new file, read back, gives the old
file's bytes. A stop at any point leaves each log whole in one form or the other.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import gzip
import hashlib
import json
import os
import resource
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from services.advisory import machine
from services.doctor import storage_shape as shape
from services.storage.atomic_write import write_text_durable
from services.storage.kept_logs import OWN_LINE, expand_lines, holds, packed_path
from services.storage.paths import quirq_state_dir
from services.timestamps import iso

CHUNK = 1024 * 1024
#: The machine's own pressure (percent of the last 10 s) at which this waits.
CPU_BUSY, MEMORY_BUSY = 30.0, 10.0
#: Less memory left than this also waits.
MEMORY_FREE = 512 * 1024 * 1024
#: This process's own memory limit: a log that needs more is left as it is.
MEMORY_MAX = 768 * 1024 * 1024
LOOK_EVERY_BYTES = 8 * CHUNK
WAIT_S, WAIT_MAX_S = 5.0, 900.0
#: An error with the disk, not with one log: these end the run.
STOPS = (errno.ENOSPC, errno.EDQUOT, errno.EFBIG, errno.EROFS)
HISTORY_KEPT = 200
REMEMBER_EVERY = 100
#: The log bytes one run takes on; the rest waits for the next.
RUN_MAX_BYTES = 4 * 1024 ** 3


class Stop(Exception):
    """End the run now; what is done is kept, the rest waits for the next run."""


def _busy() -> bool:
    now = machine.read_sample(time.time(), machine.cgroup_dir())
    short = now.memory_limit is not None and now.memory_used is not None and \
        now.memory_limit - now.memory_used + (now.memory_inactive_file or 0) < MEMORY_FREE
    return short or (now.cpu_pressure or 0) >= CPU_BUSY or (now.memory_pressure or 0) >= MEMORY_BUSY


class Pace:
    """Waits while the machine is busy; stops when the server that started this is gone."""

    def __init__(self, parent: int | None, busy: Callable[[], bool] = _busy,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._parent, self._busy, self._sleep = parent, busy, sleep
        self._since = LOOK_EVERY_BYTES      # look before the first file too
        self.waited = 0.0

    def moved(self, nbytes: int) -> None:
        self._since += nbytes
        if self._since < LOOK_EVERY_BYTES:
            return
        self._since = 0
        while True:
            if self._parent is not None and os.getppid() != self._parent:
                raise Stop("the server stopped")
            if not self._busy():
                return
            if self.waited >= WAIT_MAX_S:
                raise Stop("the machine is busy")
            self._sleep(WAIT_S)
            self.waited += WAIT_S


def running_turns(state: Path) -> set[str]:
    db = state / "engine" / "xo.db"
    if not db.exists():
        return set()
    with contextlib.closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as conn:
        return {row[0] for row in conn.execute("SELECT id FROM turns WHERE status = 'running'")}


def splitters() -> list[Callable]:
    """Each agent's ``raw_log.split``; none when the writer's own splitting is off."""
    from services.cowork_agent.adapters.loader import list_capability_providers
    from services.cowork_agent.storm.engine.raw_turns import agent_split, splitting_enabled

    found = [agent_split(agent) for agent in list_capability_providers("raw_log")] if splitting_enabled() else []
    return [split for split in found if split is not None]


@contextlib.contextmanager
def _unused(path: Path, st: os.stat_result) -> Iterator[bool]:
    """Whether ``path`` is still the file ``st`` describes and no writer has it
    open. Held: a writer takes a shared lock as it opens a log, so none can
    open this one until the block ends."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now = os.fstat(fd)
            unused = shape.stamp(now) == shape.stamp(st) and now.st_ino == st.st_ino
        except BlockingIOError:
            unused = False
        yield unused
    finally:
        os.close(fd)


def _sync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_sync_dir = _sync_file


class Repair:
    def __init__(self, state: Path, now: float, pace: Pace) -> None:
        self.state, self.now, self.pace = state, now, pace
        self.work = shape.upkeep_dir(state) / "work"
        self.seen = shape.read_state(state)
        self.running: set[str] = set()
        self.done = {"deduped": 0, "packed": 0, "bytes_before": 0, "bytes_after": 0}
        self.problems: list[str] = []
        self.no_room = False                # a log was too big for the free space
        self.failed: set[Path] = set()      # can't be read or written: not tried again in this run
        self.taken = 0
        self._looked = 0

    def run(self) -> str:
        """Returns why it ended: ``done``, or what stopped it."""
        try:
            self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.work.is_symlink():
                raise OSError(errno.ELOOP, "the working folder is a link")
            for left in self.work.iterdir():        # only this process, under the lock, writes here
                if not left.is_dir() or left.is_symlink():
                    left.unlink()
            drift = shape.find(self.state, self.now)
            for path in drift.twice:
                with contextlib.suppress(FileNotFoundError):
                    self._one(path, path.lstat(), lambda p, s, out: self._finish(p, s))
            splits = splitters()
            for path, st in drift.dedupe if splits else ():
                self._one(path, st, lambda p, s, out: self._dedupe(p, s, out, splits), "dedupe")
            # What was just deduplicated is packed from its new form.
            drift = shape.find(self.state, self.now)
            self.seen["newest"] = {path.name: shape.stamp(st) for path, st in drift.newest}
            self.seen["command_sources"] = drift.command_sources
            for path, st in drift.pack:
                self._one(path, st, self._pack)
            return "no space left" if self.no_room else "done"
        except Stop as exc:
            return str(exc)
        except OSError as exc:
            # A full disk or a failing one: nothing was replaced, so wait for the next run.
            self.problems.append(f"{type(exc).__name__}: {exc.strerror or exc}")
            return "no space left" if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG) else "a file error"
        except sqlite3.Error as exc:
            self.problems.append(f"running turns unknown: {exc}")
            return "the store can't be read"
        except Exception as exc:  # noqa: BLE001 - recorded, so a run never ends without saying why
            self.problems.append(f"{type(exc).__name__}: {exc}")
            return "an error"
        finally:
            with contextlib.suppress(OSError):
                self._remember()

    def _one(self, path: Path, st: os.stat_result, step: Callable, kind: str = "pack") -> None:
        self.pace.moved(0)
        self.running = running_turns(self.state)
        if path.stem in self.running or path in self.failed:
            return
        if path.parent.stat().st_dev != self.work.stat().st_dev:
            self._fail(path, "its folder is on another disk")
            return
        if self.taken >= RUN_MAX_BYTES:
            raise Stop("enough for one run")
        if st.st_size > shape.room(self.work):
            self.no_room = True             # a smaller one may still fit, and make room
            return
        out = self.work / path.name
        try:
            with _unused(path, st) as unused:
                if not unused:
                    return                  # a writer has it open: no work for nothing
            self.taken += st.st_size
            step(path, st, out)
        except FileNotFoundError:
            pass                            # gone since it was listed
        except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
            self._skip(path, st, f"its packed copy is damaged ({exc}); both left as they are")
        except OSError as exc:
            if exc.errno in STOPS:
                raise
            self._fail(path, f"{type(exc).__name__}: {exc.strerror or exc}")
        except (Stop, sqlite3.Error):
            raise                           # about the run, not this log
        except Exception as exc:  # noqa: BLE001 - one bad log never stops the others
            self.problems.append(f"{path.name}: {type(exc).__name__}: {exc}")
            self._leave(kind, path, st)
        finally:
            out.unlink(missing_ok=True)
        self._looked += 1
        if self._looked % REMEMBER_EVERY == 0:
            self._remember()                # a killed run doesn't look at these again

    # ── repeated blocks ──────────────────────────────────────────────────

    def _dedupe(self, path: Path, st: os.stat_result, out: Path, splits: list[Callable]) -> None:
        split = self._splitter(path, splits)
        if split is None:
            self._leave("dedupe", path, st)
            return
        from services.cowork_agent.storm.engine.raw_turns import Blocks

        encoder, before = Blocks(split), hashlib.sha256()
        with path.open("rb") as source, out.open("wb") as target:
            os.chmod(out, 0o600)
            for line in source:
                if line.startswith(OWN_LINE):       # wrapped already: wrapping it twice would hide the CLI's line
                    self._leave("dedupe", path, st)
                    return
                before.update(line)
                target.write(encoder.encode(line[:-1]) if line.endswith(b"\n") else line)
                self.pace.moved(len(line))
            target.flush()
            os.fsync(target.fileno())
        after, problems = hashlib.sha256(), []
        with out.open("rb") as check:
            for line in expand_lines(check, problems):
                after.update(line)
                self.pace.moved(len(line))
        if problems or after.digest() != before.digest():
            self.problems.append(f"{path.name}: did not rebuild exactly; left as it is")
            self._leave("dedupe", path, st)
        elif out.stat().st_size >= st.st_size:
            self._leave("dedupe", path, st)
        else:
            self._settle(out, st)
            with self._free(path, st) as free:
                if not free:
                    return
                os.replace(out, path)
                _sync_dir(path.parent)
            self._count("deduped", st.st_size, path.stat().st_size)
            self._leave("dedupe", path, path.stat())

    def _splitter(self, path: Path, splits: list[Callable]) -> Callable | None:
        """The split this log needs; None when it has nothing to split or is already split."""
        from services.cowork_agent.storm.engine.raw_turns import SPLIT_MIN_BYTES

        with path.open("rb") as lines:
            for line in lines:
                self.pace.moved(len(line))
                if line.startswith(OWN_LINE):
                    return None
                if len(line) >= SPLIT_MIN_BYTES:
                    for split in splits:
                        if split(line[:-1] if line.endswith(b"\n") else line) is not None:
                            return split
        return None

    # ── packing ──────────────────────────────────────────────────────────

    def _pack(self, path: Path, st: os.stat_result, out: Path) -> None:
        before = hashlib.sha256()
        with path.open("rb") as source, out.open("wb") as raw:
            os.chmod(out, 0o600)
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as target:
                while chunk := source.read(CHUNK):
                    before.update(chunk)
                    target.write(chunk)
                    self.pace.moved(len(chunk))
            raw.flush()
            os.fsync(raw.fileno())
        if out.stat().st_size >= st.st_size:
            self._leave("pack", path, st)
            return
        if self._digest(out) != before.digest():
            self.problems.append(f"{path.name}: did not unpack exactly; left as it is")
            self._leave("pack", path, st)
            return
        self._settle(out, st)
        target = packed_path(path)
        with self._free(path, st) as free:
            if not free:
                return
            if os.path.lexists(target):     # only a run writes these, and one run at a time
                return
            os.replace(out, target)
            _sync_dir(path.parent)          # the packed log is on disk before the plain one goes
            path.unlink()
            _sync_dir(path.parent)
        self._count("packed", st.st_size, target.stat().st_size)

    def _finish(self, path: Path, st: os.stat_result) -> None:
        """Both copies exist: drop the plain one when they're the same, else leave both."""
        target = packed_path(path)
        if st.st_mtime_ns != target.stat().st_mtime_ns:
            if holds(path, target):         # a run stopped here, then a late line: the plain file is the whole log
                _sync_file(path)
                target.unlink()
                _sync_dir(path.parent)
            else:
                self._leave("pack", path, st)       # written to again after packing: both are read
        elif self._digest(target) != self._digest(path):
            self._skip(path, st, "its packed copy differs; both left as they are")
        else:
            with self._free(path, st) as free:
                if free:
                    path.unlink()
                    _sync_dir(path.parent)
                    self._count("packed", st.st_size, target.stat().st_size)

    def _digest(self, path: Path) -> bytes:
        digest = hashlib.sha256()
        with (gzip.open(path, "rb") if path.suffix == ".gz" or path.parent == self.work else path.open("rb")) as f:
            while chunk := f.read(CHUNK):
                digest.update(chunk)
                self.pace.moved(len(chunk))
        return digest.digest()

    # ── shared ───────────────────────────────────────────────────────────

    @contextlib.contextmanager
    def _free(self, path: Path, st: os.stat_result) -> Iterator[bool]:
        with _unused(path, st) as unused:
            yield unused and path.stem not in running_turns(self.state)

    @staticmethod
    def _settle(out: Path, st: os.stat_result) -> None:
        os.chmod(out, st.st_mode & 0o777)
        os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
        _sync_file(out)                     # its time too: readers tell the two copies apart by it

    def _fail(self, path: Path, why: str) -> None:
        """Left as it is in this run; the next one tries again."""
        self.problems.append(f"{path.name}: {why}")
        self.failed.add(path)

    def _skip(self, path: Path, st: os.stat_result, why: str) -> None:
        """Left as it is, and not tried again until it changes."""
        self.problems.append(f"{path.name}: {why}")
        self._leave("pack", path, st)
        self._leave("dedupe", path, st)

    def _leave(self, kind: str, path: Path, st: os.stat_result) -> None:
        self.seen[kind][path.name] = shape.stamp(st)

    def _count(self, kind: str, before: int, after: int) -> None:
        self.done[kind] += 1
        self.done["bytes_before"] += before
        self.done["bytes_after"] += after

    def _remember(self) -> None:
        for kind, folders in (("dedupe", [shape.turns_dir(self.state)]),
                              ("pack", [shape.turns_dir(self.state), shape.commands_dir(self.state)])):
            names: set[str] = set()
            for folder in folders:
                with contextlib.suppress(OSError):
                    names.update(os.listdir(folder))
            self.seen[kind] = {name: value for name, value in self.seen[kind].items() if name in names}
        write_text_durable(shape.upkeep_dir(self.state) / "state.json", json.dumps(self.seen))


def record(state: Path, entry: dict[str, Any]) -> None:
    path = shape.upkeep_dir(state) / "history.jsonl"
    lines: list[str] = []
    with contextlib.suppress(OSError):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    write_text_durable(path, "\n".join([*lines[-(HISTORY_KEPT - 1):], json.dumps(entry)]) + "\n")


def run_once(state: Path, now: float, pace: Pace) -> dict[str, Any] | None:
    """One run, recorded; None when another process is already at it."""
    folder = shape.upkeep_dir(state)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / "lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        started = time.monotonic()
        repair = Repair(state, now, pace)
        ended = repair.run()
        entry = {"at": iso(datetime.now(timezone.utc)), "ended": ended, **repair.done,
                 "bytes_saved": repair.done["bytes_before"] - repair.done["bytes_after"],
                 "seconds": round(time.monotonic() - started, 1), "waited_s": pace.waited,
                 "problems": repair.problems[:20]}
        with contextlib.suppress(OSError):
            record(state, entry)
        return entry
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--parent", type=int, help="stop when this process is no longer the parent")
    args = parser.parse_args(argv)
    with contextlib.suppress(OSError, ValueError):
        os.nice(19)
        resource.setrlimit(resource.RLIMIT_DATA, (MEMORY_MAX, MEMORY_MAX))
        Path("/proc/self/oom_score_adj").write_text("1000")     # out of memory: this goes first, which loses nothing
    entry = run_once(quirq_state_dir(), time.time(), Pace(args.parent))
    print(json.dumps(entry))
    return 0


if __name__ == "__main__":
    sys.exit(main())
