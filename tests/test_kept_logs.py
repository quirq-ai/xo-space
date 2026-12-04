"""Reading logs that are packed, plain, or both; and the writer's hold on an open one."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from services.cowork_agent.adapters.loader import try_load_capability  # noqa: E402
from services.cowork_agent.storm.engine import raw_turns  # noqa: E402
from services.cowork_agent.storm.store import recovery  # noqa: E402
from services.storage import kept_logs  # noqa: E402
import command_log_expand  # noqa: E402
import raw_turn_expand  # noqa: E402


def claude_line(n: int) -> bytes:
    return json.dumps({"type": "assistant", "message": {"id": f"m{n}", "usage": {"input_tokens": 10 + n, "output_tokens": 5},
                                                       "content": [{"type": "text", "text": "word"}]}}).encode() + b"\n"


class KeptLogsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.turns = Path(tmp.name)

    def put(self, name: str, data: bytes) -> Path:
        path = self.turns / name
        path.write_bytes(data)
        return path

    def pack(self, name: str, data: bytes) -> Path:
        """``data`` packed as upkeep packs a log: once old, its packed copy
        keeping the old log's time. A plain part written since is newer, as
        ``kept_logs.parts`` expects: two parts with one time are the same
        copy (a pack stopped before it removed the plain file). Written now,
        both parts could share a coarse filesystem tick and read as one."""
        packed = self.put(name + ".gz", gzip.compress(data))
        old = packed.stat().st_mtime_ns - 3600 * 10**9
        os.utime(packed, ns=(old, old))
        return self.turns / name

    def test_a_writer_that_waited_out_a_swap_writes_to_the_new_file(self) -> None:
        path = self.put("a.jsonl", b"old\n")
        new = self.put("new", b"new\n")
        real = raw_turns.fcntl.flock

        def swapped_first(fd, op):
            if new.exists():
                os.replace(new, path)
            return real(fd, op)
        with mock.patch.object(raw_turns.fcntl, "flock", swapped_first):
            fd = raw_turns._open_held(path)
        os.write(fd, b"late\n")
        os.close(fd)
        self.assertEqual(path.read_bytes(), b"new\nlate\n")

    def test_recovery_reads_the_same_usage_packed_plain_or_continued(self) -> None:
        agent = next(a for a in ("claude_code",) if try_load_capability("turn_usage", agent=a))
        lines = [claude_line(n) for n in range(30)]
        self.put("plain.jsonl", b"".join(lines))
        self.pack("packed.jsonl", b"".join(lines))
        self.pack("more.jsonl", b"".join(lines[:20]))
        self.put("more.jsonl", b"".join(lines[20:]))
        usage = recovery.cut_turns_usage([(t, agent) for t in ("plain", "packed", "more")], self.turns)
        self.assertTrue(usage["plain"])
        self.assertEqual(usage["packed"], usage["plain"])
        self.assertEqual(usage["more"], usage["plain"])

    def test_the_expander_reads_a_packed_command_log_with_its_offsets(self) -> None:
        out = "line\n" * 900
        first = f"\n=== 2026-11-01T00:00:000001 ===\n$ ls 1\ncwd: /x\n[0; 0.001s]\n{out}"
        head = first[:-len(out)]
        at = len((first + head).encode())
        ref = command_log_expand.MARKER.pattern and (
            f"[output unchanged: as this command's entry above; sha256:{hashlib.sha256(out.encode()).hexdigest()}, "
            f"{len(out)} bytes; at {at}]\n")
        path = self.pack("commands.20261001T000000Z.log", (first + head + ref).encode())
        target = self.turns / "out"
        self.assertEqual(command_log_expand.main([str(path), "-o", str(target)]), 0)
        self.assertEqual(target.read_text(), first + head + out)
        self.assertEqual(command_log_expand.main([str(path) + ".gz", "-o", str(target)]), 0)
        self.assertEqual(target.read_text(), first + head + out)

    def test_the_turn_expander_reads_a_packed_log_by_either_name(self) -> None:
        split = raw_turns.agent_split("codex")
        line = b'{"method":"turn/diff/updated","params":{"diff":"' + b"q" * 9000 + b'"}}'
        encoder = raw_turns.Blocks(split)
        path = self.pack("a.jsonl", encoder.encode(line) + encoder.encode(line))
        for name in (path, kept_logs.packed_path(path)):
            self.assertEqual(raw_turn_expand.main([str(name), "-o", str(self.turns / "out")]), 0)
            self.assertEqual((self.turns / "out").read_bytes(), (line + b"\n") * 2)


if __name__ == "__main__":
    unittest.main()
