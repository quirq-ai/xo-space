"""The silent upkeep of XO's own logs: what it changes, what it leaves, and a stop at every step."""

from __future__ import annotations

import errno
import gzip
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.storm.engine import raw_turns
from services.storage import kept_logs
from services.doctor import storage_shape as shape
from services.upkeep import job, repair

DAY = 24 * 3600
QUIET = lambda: False  # noqa: E731


def old_codex(n: int = 40) -> bytes:
    diff, out = "", ['{"method":"thread/started"}']
    for i in range(n):
        diff += f"diff --git a/f{i} b/f{i}\n" + f"x{i}é\n" * 200
        out.append('{"method":"turn/diff/updated","params":{"diff":%s}}' % json.dumps(diff))
    return ("\n".join(out) + "\n").encode()


def claude_line(n: int) -> bytes:
    return json.dumps({"type": "assistant", "message": {"id": f"m{n}", "usage": {"input_tokens": 10 + n, "output_tokens": 5},
                                                       "content": [{"type": "text", "text": "word " * 60}]}}).encode() + b"\n"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.turns, self.archive = shape.turns_dir(self.state), shape.commands_dir(self.state)
        self.turns.mkdir(parents=True)
        self.archive.mkdir(parents=True)
        self.db = sqlite3.connect(self.state / "engine" / "xo.db")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE turns (id TEXT, status TEXT)")
        self.db.commit()
        self.now = time.time()
        for name, value in (("DEDUPE_MIN_BYTES", 64 * 1024), ("NEEDED_BYTES", 1)):      # small test logs
            patch = mock.patch.object(shape, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, path: Path, data: bytes, days: float) -> Path:
        path.write_bytes(data)
        os.utime(path, (self.now - days * DAY,) * 2)
        return path

    def run_once(self, now: float | None = None, **pace) -> dict:
        return repair.run_once(self.state, now or self.now, repair.Pace(None, **{"busy": QUIET, **pace}))

    def content(self, name: str) -> bytes:
        with kept_logs.open_lines(self.turns / name) as lines:
            return b"".join(kept_logs.expand_lines(lines))


class RepairTests(Base):
    def test_an_old_log_is_deduplicated_and_rebuilds_exactly_then_nothing_is_left_to_do(self) -> None:
        data = old_codex()
        path = self.put(self.turns / "a.jsonl", data, 2)
        before = path.stat()
        self.assertEqual([p.name for p, _ in shape.find(self.state, self.now).dedupe], ["a.jsonl"])
        entry = self.run_once()
        after = path.stat()
        self.assertEqual((entry["ended"], entry["deduped"], entry["problems"]), ("done", 1, []))
        self.assertLess(after.st_size, before.st_size / 4)
        self.assertEqual((after.st_mtime_ns, after.st_mode), (before.st_mtime_ns, before.st_mode))
        self.assertEqual(self.content("a.jsonl"), data)
        self.assertFalse(shape.find(self.state, self.now))
        self.assertEqual(list((self.state / "upkeep" / "work").iterdir()), [])
        self.assertEqual(self.run_once()["deduped"], 0)

    def test_fresh_running_open_and_changed_logs_are_left(self) -> None:
        data = old_codex()
        for name, days in (("fresh", 0.5), ("running", 20), ("open", 20), ("other", 20)):
            self.put(self.turns / f"{name}.jsonl", data, days)
        self.db.execute("INSERT INTO turns VALUES ('running', 'running')")
        self.db.commit()
        fd = raw_turns._open_held(self.turns / "open.jsonl")
        self.addCleanup(os.close, fd)
        entry = self.run_once()
        self.assertEqual((entry["deduped"], entry["packed"]), (1, 1))
        os.write(fd, b'{"late":1}\n')
        self.assertTrue((self.turns / "open.jsonl").read_bytes().endswith(b'{"late":1}\n'))
        for name in ("fresh", "running"):
            self.assertEqual((self.turns / f"{name}.jsonl").read_bytes(), data)

    def test_a_log_that_does_not_rebuild_is_left_and_not_tried_again(self) -> None:
        data = old_codex()
        path = self.put(self.turns / "a.jsonl", data, 2)
        with mock.patch.object(repair, "expand_lines", lambda lines, problems: iter([b"wrong"])):
            entry = self.run_once()
        self.assertEqual((path.read_bytes(), entry["deduped"], len(entry["problems"])), (data, 0, 1))
        self.assertFalse(shape.find(self.state, self.now))

    def test_a_full_disk_stops_the_run_and_leaves_the_originals(self) -> None:
        data = old_codex()
        path = self.put(self.turns / "a.jsonl", data, 20)
        with mock.patch.object(repair.os, "fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            entry = self.run_once()
        self.assertEqual((path.read_bytes(), entry["ended"]), (data, "no space left"))
        with mock.patch.object(shape.shutil, "disk_usage", return_value=mock.Mock(free=1000, total=0)):
            self.assertEqual(self.run_once()["ended"], "no space left")
        self.assertEqual(sorted(p.name for p in self.turns.iterdir()), ["a.jsonl"])
        self.assertEqual((self.run_once()["ended"], self.content("a.jsonl")), ("done", data))

    def test_a_busy_machine_is_waited_for_then_left(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 2)
        slept = []
        entry = self.run_once(busy=lambda: True, sleep=slept.append)
        self.assertEqual((entry["ended"], entry["deduped"], sum(slept)), ("the machine is busy", 0, repair.WAIT_MAX_S))

    def test_short_memory_counts_as_busy(self) -> None:
        for free, busy in ((repair.MEMORY_FREE - 1, True), (repair.MEMORY_FREE, False)):
            sample = repair.machine.Sample(at=0, memory_limit=8 << 30, memory_used=(8 << 30) - free + 7,
                                           memory_inactive_file=7)
            with mock.patch.object(repair.machine, "read_sample", return_value=sample):
                self.assertEqual(repair._busy(), busy)

    def test_it_stops_when_its_server_is_gone(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 2)
        entry = repair.run_once(self.state, self.now, repair.Pace(1, QUIET))
        self.assertEqual((entry["ended"], entry["deduped"]), ("the server stopped", 0))

    def test_an_unreadable_store_changes_nothing(self) -> None:
        self.db.execute("DROP TABLE turns")
        self.db.commit()
        data = old_codex()
        path = self.put(self.turns / "a.jsonl", data, 20)
        self.assertEqual((self.run_once()["ended"], path.read_bytes()), ("the store can't be read", data))

    def test_one_run_at_a_time(self) -> None:
        (self.state / "upkeep").mkdir()
        fd = os.open(self.state / "upkeep" / "lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        repair.fcntl.flock(fd, repair.fcntl.LOCK_EX)
        self.assertIsNone(self.run_once())


class PackTests(Base):
    def test_old_logs_are_packed_after_14_days_and_read_the_same(self) -> None:
        codex, claude = old_codex(), b"".join(map(claude_line, range(40)))
        self.put(self.turns / "codex.jsonl", codex, 15)
        self.put(self.turns / "claude.jsonl", claude, 15)
        self.put(self.turns / "recent.jsonl", claude, 13)
        was = (self.turns / "claude.jsonl").stat()
        entry = self.run_once()
        self.assertEqual((entry["deduped"], entry["packed"]), (1, 2))
        self.assertEqual(sorted(p.name for p in self.turns.iterdir()),
                         ["claude.jsonl.gz", "codex.jsonl.gz", "recent.jsonl"])
        packed = self.turns / "claude.jsonl.gz"
        self.assertEqual((packed.stat().st_mtime_ns, packed.stat().st_mode), (was.st_mtime_ns, was.st_mode))
        self.assertEqual((self.content("codex.jsonl"), self.content("claude.jsonl")), (codex, claude))
        self.assertFalse(shape.find(self.state, self.now))
        self.assertFalse(shape.find(self.state, self.now + 0.5 * DAY))
        self.assertTrue(shape.find(self.state, self.now + 2 * DAY).pack)        # the recent one, when it is 14 days old

    def entry(self, n: int, output: str) -> str:
        return f"\n=== 2026-11-01T00:00:{n:06d} ===\n$ ls {n}\ncwd: /x\n[0; 0.001s]\n{output}"

    def test_command_logs_are_packed_but_the_newest_500_runs(self) -> None:
        for name, start in (("1", 0), ("2", 300), ("3", 600)):
            text = "".join(self.entry(n, "out\n" * 30) for n in range(start, start + 300))
            self.put(self.archive / f"commands.2026110{name}T000000Z.log", text.encode(), 20)
        self.put(self.archive.parent / "commands.log", b"".join(self.entry(n, "x\n").encode() for n in range(900, 950)), 0)
        self.assertEqual(self.run_once()["packed"], 1)      # 50 live + 300 + 300 covers the newest 500
        self.assertEqual(sorted(p.name[8:17] + p.suffix for p in self.archive.iterdir()),
                         [".20261101.gz", ".20261102.log", ".20261103.log"])


class OddFilesTests(Base):
    def test_one_bad_file_never_stops_the_others(self) -> None:
        good, bad = old_codex(), self.put(self.turns / "a.jsonl", old_codex(), 20)
        self.put(self.turns / "b.jsonl", good, 20)
        bad.chmod(0)
        if os.access(bad, os.R_OK):
            self.skipTest("this user reads anything")
        entry = self.run_once()
        self.assertEqual((entry["ended"], entry["packed"], len(entry["problems"])), ("done", 1, 1))
        bad.chmod(0o600)                    # its permissions mended: the next run does it
        self.assertEqual(self.run_once()["packed"], 1)
        self.assertEqual(self.content("a.jsonl"), good)

    def test_empty_truncated_linked_and_folder_entries_are_safe(self) -> None:
        outside = self.put(self.state / "outside.jsonl", old_codex(), 20)
        (self.turns / "link.jsonl").symlink_to(outside)
        (self.turns / "folder.jsonl").mkdir()
        self.put(self.turns / "empty.jsonl", b"", 20)
        cut = old_codex()[:-5000]
        self.put(self.turns / "cut.jsonl", cut, 20)
        entry = self.run_once()
        self.assertEqual((entry["ended"], entry["packed"], entry["problems"]), ("done", 1, []))
        self.assertEqual((self.content("cut.jsonl"), outside.read_bytes()), (cut, old_codex()))
        self.assertTrue((self.turns / "link.jsonl").is_symlink())
        self.assertFalse(shape.find(self.state, self.now))

    def test_a_corrupt_packed_copy_never_costs_the_plain_one(self) -> None:
        data = b"".join(map(claude_line, range(40)))
        for name, rubbish in (("x", b"not gzip"), ("y", gzip.compress(data)[:-40]), ("z", gzip.compress(b"other"))):
            path = self.put(self.turns / f"{name}.jsonl", data, 20)
            self.put(kept_logs.packed_path(path), rubbish, 20)
            self.assertEqual(self.content(path.name), data)
        entry = self.run_once()
        self.assertEqual((entry["ended"], len(entry["problems"])), ("done", 3))
        for name in "xyz":
            self.assertEqual((self.turns / f"{name}.jsonl").read_bytes(), data)
            self.assertEqual(self.content(f"{name}.jsonl"), data)
        self.assertFalse(shape.find(self.state, self.now))

    def test_a_clock_moved_back_or_a_file_from_the_future_changes_nothing(self) -> None:
        path = self.put(self.turns / "a.jsonl", old_codex(), 20)
        self.assertEqual(self.run_once(now=self.now - 60 * DAY)["packed"], 0)
        self.assertTrue(path.exists())
        self.assertEqual(self.run_once()["packed"], 1)
        self.assertEqual(self.run_once(now=self.now - 60 * DAY)["ended"], "done")
        self.assertEqual(self.content("a.jsonl"), old_codex())

    def test_a_log_too_big_for_the_free_space_is_left_and_a_smaller_one_still_done(self) -> None:
        big, small = old_codex(60), b"".join(map(claude_line, range(40)))
        self.put(self.turns / "a.jsonl", big, 20)
        self.put(self.turns / "b.jsonl", small, 20)
        with mock.patch.object(shape.shutil, "disk_usage", return_value=mock.Mock(free=200_000, total=0)):
            entry = self.run_once()
        self.assertEqual((entry["ended"], entry["packed"]), ("no space left", 1))
        self.assertEqual((self.turns / "a.jsonl").read_bytes(), big)


class SecondReviewTests(Base):
    def test_a_log_with_old_diffs_then_wrapped_lines_still_reads_as_the_cli_wrote_it(self) -> None:
        new = b'{"method":"turn/diff/updated","params":{"diff":"' + b"q" * 9000 + b'"}}'
        stored = old_codex() + raw_turns.Blocks(raw_turns.agent_split("codex")).encode(new)
        path, truth = self.put(self.turns / "m.jsonl", stored, 2), old_codex() + new + b"\n"
        self.assertEqual(self.content("m.jsonl"), truth)
        self.assertEqual((self.run_once()["deduped"], path.read_bytes()), (0, stored))
        self.assertEqual(self.content("m.jsonl"), truth)
        self.assertFalse(shape.find(self.state, self.now))      # not looked at again
        self.assertEqual(self.run_once(now=self.now + 20 * DAY)["packed"], 1)
        self.assertEqual(self.content("m.jsonl"), truth)

    def test_an_unexpected_error_in_one_log_never_stops_the_others(self) -> None:
        data, real = old_codex(), repair.Repair._dedupe
        for name in "abc":
            self.put(self.turns / f"{name}.jsonl", data, 2)

        def dedupe(this, path, *rest):
            if path.name == "a.jsonl":
                raise KeyError("bytes")
            return real(this, path, *rest)
        with mock.patch.object(repair.Repair, "_dedupe", dedupe):
            entry = self.run_once()
        self.assertEqual((entry["ended"], entry["deduped"], len(entry["problems"])), ("done", 2, 1))
        self.assertEqual((self.turns / "a.jsonl").read_bytes(), data)
        self.assertFalse(shape.find(self.state, self.now))      # not tried again until it changes
        self.run_once(now=self.now + 20 * DAY)                  # still compressed when old
        self.assertTrue((self.turns / "a.jsonl.gz").exists())
        self.assertEqual(self.content("a.jsonl"), data)


class BoundedRunTests(Base):
    def test_a_run_takes_on_so_much_and_the_next_goes_on(self) -> None:
        data = b"".join(map(claude_line, range(400)))
        for i in range(5):
            self.put(self.turns / f"{i}.jsonl", data, 20)
        ends = []
        with mock.patch.object(repair, "RUN_MAX_BYTES", 2 * len(data)):
            # Each log is looked at for repeats, then packed: ten logs' worth of reading, two a run.
            for _ in range(6):
                entry = self.run_once()
                ends.append((entry["ended"], entry["packed"]))
        self.assertEqual(sum(packed for _, packed in ends), 5)
        self.assertTrue(all(packed <= 2 for _, packed in ends))
        self.assertEqual((ends[0][0], ends[-1][0]), ("enough for one run", "done"))

    def test_a_log_a_writer_has_open_costs_no_work(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 20)
        fd = raw_turns._open_held(self.turns / "a.jsonl")
        self.addCleanup(os.close, fd)
        with mock.patch.object(repair.Repair, "_pack") as pack, mock.patch.object(repair.Repair, "_dedupe") as dedupe:
            self.assertEqual(self.run_once()["ended"], "done")
        self.assertFalse(pack.called or dedupe.called)


class LateWriteTests(Base):
    """Storm can write to a turn's log after the turn is marked finished, even after it was packed."""

    def late(self, name: str, line: bytes, split=None) -> None:
        fd = raw_turns._open_held(self.turns / name)
        try:
            os.write(fd, raw_turns.Blocks(split).encode(line))
        finally:
            os.close(fd)

    def settle(self, days: float, data: bytes = b"") -> bytes:
        data = data or old_codex()
        self.put(self.turns / "a.jsonl", data, days)
        self.run_once()
        return data

    def test_lines_after_packing_are_all_read_in_order_and_survive_later_runs(self) -> None:
        split = try_load_capability("raw_log", agent="codex").split
        data = self.settle(20)
        late = [old_codex().splitlines()[-1], b'{"late":2}']
        for line in late:
            self.late("a.jsonl", line, split)
        want = data + b"".join(line + b"\n" for line in late)
        self.assertEqual(sorted(p.name for p in self.turns.iterdir()), ["a.jsonl", "a.jsonl.gz"])
        self.assertEqual(self.content("a.jsonl"), want)
        for days in (0, 2, 20, 21):
            entry = self.run_once(now=self.now + days * DAY)
            self.assertEqual((entry["ended"], entry["problems"]), ("done", []))
            self.assertEqual(self.content("a.jsonl"), want, f"after {days} days")
        self.assertFalse(shape.find(self.state, self.now + 22 * DAY))

    def test_a_late_line_after_a_run_killed_between_its_two_last_steps_repeats_nothing(self) -> None:
        data = b"".join(map(claude_line, range(400)))
        path = self.put(self.turns / "a.jsonl", data, 20)
        self.put(kept_logs.packed_path(path), gzip.compress(data), 20)      # as the kill left it
        self.late("a.jsonl", b'{"late":1}')
        want = data + b'{"late":1}\n'
        self.assertEqual(self.content("a.jsonl"), want)
        for days in (0, 2, 20, 21):
            self.run_once(now=self.now + days * DAY)
            self.assertEqual(self.content("a.jsonl"), want, f"after {days} days")
        self.assertFalse(shape.find(self.state, self.now + 22 * DAY))


#: One interpreter for the whole sweep: it imports repair once, then forks a
#: child per kill point (it runs no threads, so the fork is safe). The child
#: counts disk calls from zero and SIGKILLs itself at the chosen one, exactly
#: as a fresh process per point would; the parent reports how it ended.
#: fsync is counted but not performed: a SIGKILL never loses what the page
#: cache holds, so only the order of the calls matters here, and real
#: fsyncs were most of this test's time.
_KILL_SWEEP = (
    "import os,sys,time,traceback\n"
    "from pathlib import Path\n"
    "from services.upkeep import repair\n"
    "for line in sys.stdin:\n"
    "    tmp, at, when, err = line.split('\\t'); at, err = int(at), err.strip()\n"
    "    pid = os.fork()\n"
    "    if pid == 0:\n"
    "        count = [0]\n"
    "        def wrap(name):\n"
    "            real = getattr(os, name) if name != 'fsync' else (lambda fd: None)\n"
    "            def call(*a, **k):\n"
    "                count[0] += 1\n"
    "                if count[0] == at and when == 'before': os.kill(os.getpid(), 9)\n"
    "                try:\n"
    "                    return real(*a, **k)\n"
    "                finally:\n"
    "                    if count[0] == at: os.kill(os.getpid(), 9)\n"
    "            setattr(os, name, call)\n"
    "        for n in ('fsync', 'replace', 'link', 'unlink', 'utime', 'chmod'): wrap(n)\n"
    "        try:\n"
    "            repair.run_once(Path(tmp), time.time(), repair.Pace(None, lambda: False))\n"
    "        except BaseException:\n"
    "            Path(err).write_text(traceback.format_exc())\n"
    "            os._exit(1)\n"
    "        os._exit(0)\n"
    "    _, status = os.waitpid(pid, 0)\n"
    "    print(-os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status), flush=True)\n")


class StoppedAnywhereTests(Base):
    def test_a_kill_before_or_after_every_disk_step_loses_nothing_and_the_next_run_finishes(self) -> None:
        codex, claude = old_codex(30), b"".join(map(claude_line, range(40)))
        want = {"codex.jsonl": codex, "claude.jsonl": claude}
        driver = subprocess.Popen([sys.executable, "-c", _KILL_SWEEP], cwd=ROOT, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(driver.wait, 30)
        self.addCleanup(driver.stdin.close)
        err = Path(tempfile.mkdtemp()) / "child-error.txt"
        self.addCleanup(lambda: err.unlink(missing_ok=True) or err.parent.rmdir())
        steps = 0
        for at in range(1, 80):
            for when in ("before", "after"):
                with tempfile.TemporaryDirectory() as tmp:
                    state = Path(tmp)
                    turns = shape.turns_dir(state)
                    turns.mkdir(parents=True)
                    for name, data in want.items():
                        self.put(turns / name, data, 20)
                    driver.stdin.write(f"{tmp}\t{at}\t{when}\t{err}\n")
                    driver.stdin.flush()
                    returncode = int(driver.stdout.readline())
                    killed = returncode == -signal.SIGKILL
                    self.assertTrue(killed or returncode == 0, err.read_text() if err.exists() else returncode)
                    for name, data in want.items():     # whole right after the kill
                        with kept_logs.open_lines(turns / name) as lines:
                            self.assertEqual(b"".join(kept_logs.expand_lines(lines)), data, (at, when, name))
                    with mock.patch.object(os, "fsync"):     # durability is not what this checks
                        entry = repair.run_once(state, time.time(), repair.Pace(None, QUIET))
                    self.assertEqual((entry["ended"], entry["problems"]), ("done", []), (at, when))
                    self.assertEqual(sorted(p.name for p in turns.iterdir()), ["claude.jsonl.gz", "codex.jsonl.gz"])
                    for name, data in want.items():
                        with kept_logs.open_lines(turns / name) as lines:
                            self.assertEqual(b"".join(kept_logs.expand_lines(lines)), data, (at, when, name))
                    self.assertEqual(list((state / "upkeep" / "work").iterdir()), [])
            steps += killed
            if not killed:
                break
        self.assertGreater(steps, 25)
        self.assertLess(at, 79)


class CurrentWriterTests(Base, unittest.IsolatedAsyncioTestCase):
    async def test_what_the_current_writer_writes_is_already_in_shape(self) -> None:
        with mock.patch.object(raw_turns, "turn_logs_dir", return_value=self.turns):
            writer = raw_turns.RawTurnLog("s", raw_turns.agent_split("codex"))
            writer.begin("new")
            for line in old_codex(120).splitlines():
                writer.line(line)
                if writer._queued > 1024 * 1024:
                    await writer._writer
            await writer.close()
        path = self.turns / "new.jsonl"
        self.assertEqual(writer.dropped, 0)
        self.assertGreater(path.stat().st_size, shape.DEDUPE_MIN_BYTES)
        self.assertEqual(self.content("new.jsonl"), old_codex(120))
        written = path.read_bytes()
        os.utime(path, (self.now - 2 * DAY,) * 2)
        self.assertEqual(self.run_once()["deduped"], 0)         # looked at once, already right
        self.assertEqual(path.read_bytes(), written)
        self.assertFalse(shape.find(self.state, self.now))      # and never again
        self.assertFalse(shape.find(self.state, self.now + DAY))


class NeededTests(Base):
    def test_only_enough_bytes_count_and_no_log_is_opened(self) -> None:
        size = len(old_codex())
        for name in "ab":
            self.put(self.turns / f"{name}.jsonl", old_codex(), 2).chmod(0)
        self.put(self.turns / "fresh.jsonl", old_codex(), 0.5)
        with mock.patch.object(shape, "_newest_runs", side_effect=AssertionError):
            for threshold, want in ((2 * size, True), (2 * size + 1, False)):
                with mock.patch.object(shape, "NEEDED_BYTES", threshold):
                    self.assertIs(shape.needed(self.state, self.now), want)
        with mock.patch.object(shape.shutil, "disk_usage", return_value=mock.Mock(free=size - 1, total=0)):
            self.assertFalse(shape.needed(self.state, self.now))        # no room to rewrite any of them

    def test_a_log_is_counted_once(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 20)
        self.assertEqual(shape.out_of_shape(self.state, self.now), len(old_codex()))

    def test_only_the_newest_command_runs_never_start_another_run(self) -> None:
        log = self.put(self.archive / "commands.20261101T000000Z.log", b"x" * 9000, 20)
        self.assertTrue(shape.needed(self.state, self.now))
        self.assertEqual(self.run_once()["ended"], "done")
        self.assertFalse(shape.needed(self.state, self.now + 30 * DAY))
        log.unlink()                                                    # and once gone they hide nothing
        self.put(self.archive / "commands.20261102T000000Z.log", b"x" * 9000, 20)
        self.assertTrue(shape.needed(self.state, self.now))

    def test_new_command_runs_expire_an_archive_exemption_at_the_threshold(self) -> None:
        mib = 1024 ** 2
        old = self.put(self.archive / "commands.20261101T000000Z.log", b"x" * (4 * mib), 20)
        self.assertEqual(self.run_once()["packed"], 0)
        pending = self.put(self.turns / "pending.jsonl", b"", 20)
        with pending.open("r+b") as log:
            log.truncate(510 * mib)
        os.utime(pending, (self.now - 20 * DAY,) * 2)
        runs = b"".join(b"=== 2026 run%d ===\n$ c\ncwd: /\n[0; 1s]\n" % n for n in range(500))
        live = self.archive.parent / "commands.log"
        with mock.patch.object(shape, "NEEDED_BYTES", 512 * mib), \
                mock.patch.object(shape, "room", return_value=1024 * mib):
            self.assertFalse(shape.needed(self.state, self.now))
            for path in (live, self.archive / "commands.20261102T000000Z.log"):
                with self.subTest(path=path):
                    self.put(path, runs, 1)
                    self.assertIn(old, [item for item, _ in shape.find(self.state, self.now).pack])
                    with mock.patch.object(shape, "_newest_runs", side_effect=AssertionError):
                        self.assertEqual(shape.out_of_shape(self.state, self.now), 514 * mib)
                        self.assertTrue(shape.needed(self.state, self.now))
                    path.unlink()
        pending.unlink()
        self.put(live, runs, 0)
        self.assertEqual(self.run_once()["packed"], 1)
        self.assertFalse(old.exists())
        self.assertEqual(gzip.decompress(kept_logs.packed_path(old).read_bytes()), b"x" * (4 * mib))
        self.assertEqual(live.read_bytes(), runs)

    def test_a_log_in_use_or_failed_once_is_still_work(self) -> None:
        for name, days, how in (("open", 20, None), ("off", 2, mock.patch.object(repair, "splitters", return_value=[])),
                                ("failed", 2, mock.patch.object(repair.Repair, "_dedupe", side_effect=OSError(5, "io")))):
            with self.subTest(name):
                path = self.put(self.turns / f"{name}.jsonl", old_codex(), days)
                fd = raw_turns._open_held(path) if how is None else None
                with how or mock.MagicMock():
                    self.assertEqual(self.run_once()["ended"], "done")
                if fd is not None:
                    os.close(fd)
                self.assertTrue(shape.needed(self.state, self.now))
                entry = self.run_once()
                self.assertEqual((entry["ended"], entry["deduped"]), ("done", 1))
                self.assertFalse(shape.needed(self.state, self.now))
                self.assertEqual(self.content(path.name), old_codex())

    def test_logs_left_then_deleted_hide_no_later_ones(self) -> None:
        path = self.put(self.turns / "a.jsonl", old_codex(), 20)
        fd = raw_turns._open_held(path)
        self.run_once()
        os.close(fd)
        path.unlink()
        self.put(self.turns / "b.jsonl", old_codex(), 2)
        self.assertTrue(shape.needed(self.state, self.now))

    def test_a_run_that_stopped_is_started_again(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 2)
        self.run_once(busy=lambda: True, sleep=lambda s: None)
        self.assertTrue(shape.needed(self.state, self.now))


class JobTests(Base, unittest.IsolatedAsyncioTestCase):
    async def test_nothing_out_of_shape_starts_no_process(self) -> None:
        with mock.patch.object(job, "quirq_state_dir", return_value=self.state), \
                mock.patch.object(job.commands, "run") as run:
            await job.tick()
        run.assert_not_called()

    async def test_a_lasting_failure_is_tried_once_a_day(self) -> None:
        self.put(self.turns / "a.jsonl", old_codex(), 2)

        async def run(*_a, **_k):
            with mock.patch.object(repair.Repair, "_dedupe", side_effect=OSError(5, "io")):
                return mock.Mock(ok=True, output=json.dumps(self.run_once()))
        with mock.patch.object(job, "quirq_state_dir", return_value=self.state), \
                mock.patch.object(job.commands, "run", side_effect=run) as started:
            for day in (1, 2, 3):
                await job.tick()
                self.assertEqual((started.call_count, job._next_s), (day, job.EVERY_S))

    async def test_it_finds_repairs_and_records_by_itself(self) -> None:
        data = old_codex(180)       # the process has the real limit on size
        self.assertGreater(len(data), 4 * 1024 ** 2)
        self.put(self.turns / "a.jsonl", data, 20)
        with mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(self.state), "QUIRQ_COMMAND_LOG": "off"}), \
                mock.patch.object(repair, "WAIT_S", 0):
            await job.tick()
        last = json.loads((self.state / "upkeep" / "history.jsonl").read_text().splitlines()[-1])
        if last["ended"] == "the machine is busy":
            self.skipTest("the machine is busy")
        self.assertEqual((last["ended"], last["deduped"], last["packed"]), ("done", 1, 1))
        self.assertEqual(self.content("a.jsonl"), data)
        self.assertTrue(gzip.decompress((self.turns / "a.jsonl.gz").read_bytes()))


if __name__ == "__main__":
    unittest.main()
