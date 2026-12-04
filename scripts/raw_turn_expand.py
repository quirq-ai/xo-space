#!/usr/bin/env python3
"""Restore a raw turn log's split lines to the (redacted) lines storm wrote, byte for byte."""

from __future__ import annotations

import argparse
import io
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.storage.kept_logs import expand_lines, open_lines, parts  # noqa: E402


def expand(data: bytes) -> tuple[bytes, list[str]]:
    problems: list[str] = []
    return b"".join(expand_lines(io.BytesIO(data), problems)), problems     # lines end at b"\n" only


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("log", type=Path)
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--check", action="store_true", help="resolve everything; write nothing")
    args = parser.parse_args(argv)
    problems: list[str] = []
    size_in = sum(part.stat().st_size for part in parts(args.log))
    size_out = 0
    with open_lines(args.log) as f:
        sink = None if args.check else (args.output.open("wb") if args.output else sys.stdout.buffer)
        try:
            for line in expand_lines(f, problems):
                size_out += len(line)
                if sink is not None:
                    sink.write(line)
        finally:
            if sink is not None and args.output:
                sink.close()
    for problem in problems:
        print(f"{args.log}: {problem}", file=sys.stderr)
    if args.check:
        print(f"{args.log}: {len(problems)} problem(s); {size_in} bytes -> {size_out}")
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, EOFError, zlib.error) as exc:
        sys.exit(f"can't read the log: {exc}")
