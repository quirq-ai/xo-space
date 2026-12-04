"""Read a kept log whatever shape it is in: plain, gzipped once old, or with repeated blocks stored once."""
# Standard library only: the scripts that expand logs by hand import this too.

from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator

#: Starts every line the raw turn log writes in its own envelope.
OWN_LINE = b'{"xo.raw"'


def packed_path(path: Path) -> Path:
    return path.with_name(path.name + ".gz")


def parts(path: Path) -> list[Path]:
    """The files that hold ``path``'s content, in order; empty when there are none.

    A log written to again after it was packed has both: the packed part, then
    the new lines. A run stopped just before it removed the plain file also
    leaves both: that plain file is the whole log, maybe written to since
    (``holds``), and only it is read.
    """
    if path.suffix == ".gz":
        return [path] if path.is_file() else []
    found = [p for p in (packed_path(path), path) if p.is_file()]
    if len(found) == 2 and (found[0].stat().st_mtime_ns == found[1].stat().st_mtime_ns or holds(path, found[0])):
        return found[1:]
    return found


def holds(plain: Path, packed: Path) -> bool:
    """Whether ``plain`` starts with everything in ``packed``; stops at the first difference."""
    try:
        with plain.open("rb") as whole, gzip.open(packed, "rb") as start:
            while chunk := start.read(64 * 1024):
                if whole.read(len(chunk)) != chunk:
                    return False
        return True
    except (EOFError, zlib.error, gzip.BadGzipFile):
        return False                        # damaged: nothing is known about it


def _open(part: Path) -> BinaryIO:
    return gzip.open(part, "rb") if part.suffix == ".gz" else part.open("rb")


@contextmanager
def open_lines(path: Path) -> Iterator[Iterator[bytes]]:
    """``path``'s lines as bytes, unpacked; FileNotFoundError when neither form exists."""
    handles: list[BinaryIO] = []
    try:
        try:
            handles.extend(map(_open, parts(path)))
        except FileNotFoundError:           # packed between the look and the open
            while handles:
                handles.pop().close()
            handles.extend(map(_open, parts(path)))
        if not handles:
            raise FileNotFoundError(2, "No such log, plain or packed", str(path))
        yield itertools.chain.from_iterable(handles)
    finally:
        for handle in handles:
            handle.close()


def expand_lines(lines: Iterable[bytes], problems: list[str] | None = None) -> Iterator[bytes]:
    """Each input line (with its newline) as the CLI's own line(s)."""
    blocks: dict[str, bytes] = {}
    for number, line in enumerate(lines, 1):
        if not line.startswith(OWN_LINE):
            yield line
            continue
        try:
            record = json.loads(line)
            kind = record["xo.raw"]
        except (ValueError, KeyError, TypeError):
            yield line                      # not one of the writer's own
            continue
        if kind == "line":
            yield record["bytes"].encode("latin-1") + b"\n"
        elif kind == "block":
            data = record["bytes"].encode("latin-1")
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                if problems is not None:
                    problems.append(f"line {number}: a block's bytes don't match its sha256")
            blocks[record["sha256"]] = data
        elif kind == "diff":
            missing = [name for name in record["blocks"] if name not in blocks]
            if missing:
                if problems is not None:
                    problems.append(f"line {number}: {len(missing)} block(s) not defined above, e.g. {missing[0][:12]}…")
                yield line
                continue
            yield (record["pre"].encode("latin-1") + b"".join(blocks[name] for name in record["blocks"])
                   + record["post"].encode("latin-1") + b"\n")
        else:
            if problems is not None:
                problems.append(f"line {number}: unknown xo.raw kind {kind!r}")
            yield line
