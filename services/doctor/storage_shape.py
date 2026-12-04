"""Are XO's own logs in the shape this version expects? Only reads.

``needed`` is the cheap look (names, sizes and ages; no log is opened) that
decides whether ``services.upkeep`` starts; ``find`` lists the logs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from services.storage.kept_logs import packed_path

DAY_S = 24 * 3600
#: A log this fresh is left alone.
SETTLED_S = DAY_S
#: A log is packed (gzip) this long after its last write.
PACK_AFTER_S = 14 * DAY_S
#: Smaller logs hold too little repetition to look for; they are packed later anyway.
DEDUPE_MIN_BYTES = 4 * 1024 ** 2
#: Fewer bytes out of shape than this start nothing (about two days of new logs).
NEEDED_BYTES = 512 * 1024 ** 2
#: Never take the disk below this much free space.
DISK_RESERVE = 1024 ** 3
#: A file this small frees no disk block when packed.
PACK_MIN_BYTES = 4096
#: The newest command runs are never packed.
COMMAND_RUNS_PLAIN = 500

_RUN = re.compile(rb"^=== \S+(?: [^\n]*)? ===\n\$ [^\n]*\ncwd: [^\n]*\n\[[^\n]*\]$", re.M)


def turns_dir(state: Path) -> Path:
    return state / "engine" / "turns"


def commands_dir(state: Path) -> Path:
    return state / "inbox" / "activity" / "archive"


def upkeep_dir(state: Path) -> Path:
    return state / "upkeep"


def stamp(st: os.stat_result) -> list[int]:
    return [st.st_size, st.st_mtime_ns]


@dataclass
class Drift:
    """Logs out of shape, as (path, its stat when seen)."""

    dedupe: list[tuple[Path, os.stat_result]] = field(default_factory=list)
    pack: list[tuple[Path, os.stat_result]] = field(default_factory=list)
    #: Old command logs that stay plain: they hold the newest runs.
    newest: list[tuple[Path, os.stat_result]] = field(default_factory=list)
    command_sources: dict[str, list[int]] = field(default_factory=dict)
    #: Logs whose packed and plain copies are both there (a stopped run).
    twice: list[Path] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.dedupe or self.pack or self.twice)


def read_state(state: Path) -> dict[str, Any]:
    """What the repair remembers: logs it looked at and left as they are."""
    try:
        value = json.loads((upkeep_dir(state) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = None
    value = value if isinstance(value, dict) else {}
    # Only a name -> stamp map is trusted; anything else is looked at afresh.
    return {key: value[key] if isinstance(value.get(key), dict) else {}
            for key in ("dedupe", "pack", "newest", "command_sources")}


def room(folder: Path) -> int:
    """The largest log there is free space to rewrite in ``folder``."""
    disk = shutil.disk_usage(folder)
    return disk.free - min(DISK_RESERVE, disk.total // 50)


def out_of_shape(state: Path, now: float) -> int:
    """The bytes a run could take on, without opening a log."""
    drift, fits = find(state, now, open_logs=False), room(state)
    sizes = {path: st.st_size for path, st in (*drift.dedupe, *drift.pack)}
    return sum(size for size in sizes.values() if size <= fits)


def needed(state: Path, now: float) -> bool:
    return out_of_shape(state, now) >= NEEDED_BYTES


def find(state: Path, now: float, open_logs: bool = True) -> Drift:
    seen = read_state(state)
    drift = Drift()
    turns, packed = _files(turns_dir(state), ".jsonl")
    for path, st in turns:
        age = now - st.st_mtime
        if age >= SETTLED_S and st.st_size >= DEDUPE_MIN_BYTES and seen["dedupe"].get(path.name) != stamp(st) \
                and path.name not in packed:    # beside a packed one, its bytes say which lines are repeated
            drift.dedupe.append((path, st))
        if age >= PACK_AFTER_S:
            _packable(drift, seen, path, st, packed)
    logs, packed = _files(commands_dir(state), ".log")
    old = [(p, st) for p, st in logs if now - st.st_mtime >= PACK_AFTER_S]
    if old:
        live = commands_dir(state).parent / "commands.log"
        sources = {path.name: stamp(st) for path, st in logs}
        try:
            sources[live.name] = stamp(live.stat())
        except FileNotFoundError:
            pass
        except OSError:
            # Force a fresh look if source metadata can't be read reliably.
            sources[live.name] = []
        newest = (_newest_runs(live, logs) if open_logs
                  else {p.name for p, st in old if seen["newest"].get(p.name) == stamp(st)})
        exempt = newest.intersection(path.name for path, _ in old)
        if exempt:
            oldest = min(exempt)
            drift.command_sources = {name: source for name, source in sources.items()
                                     if name == live.name or name >= oldest}
            # An append or rotation can displace an exemption without touching that archive.
            if not open_logs and (sources.get(live.name) == [] or drift.command_sources != seen["command_sources"]):
                exempt.clear()
        for path, st in old:
            if path.name in exempt:
                drift.newest.append((path, st))
            else:
                _packable(drift, seen, path, st, packed)
    return drift


def _packable(drift: Drift, seen: dict[str, Any], path: Path, st: os.stat_result, packed: set[str]) -> None:
    if path.name in packed:
        # Both copies: finish a stopped run, once. One that differs is remembered and left.
        if seen["pack"].get(path.name) != stamp(st):
            drift.twice.append(path)
    elif st.st_size > PACK_MIN_BYTES and seen["pack"].get(path.name) != stamp(st):
        drift.pack.append((path, st))


def _files(folder: Path, suffix: str) -> tuple[list[tuple[Path, os.stat_result]], set[str]]:
    """The plain logs in ``folder``, and the names of those that have a packed copy."""
    found, packed, gz = [], set(), packed_path(Path(suffix)).name
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.endswith(gz):
                    packed.add(entry.name[:len(suffix) - len(gz)])
                elif entry.name.endswith(suffix):
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        found.append((Path(entry.path), st))
    except OSError:
        return [], packed
    return sorted(found, key=lambda one: one[0].name), packed


def _newest_runs(live: Path, logs: list[tuple[Path, os.stat_result]]) -> set[str]:
    """The archived logs that hold any of the newest ``COMMAND_RUNS_PLAIN`` runs."""
    runs: set[bytes] = set()        # distinct: a command that printed the log isn't counted as its runs again
    kept: set[str] = set()
    for path in [live, *(p for p, _ in reversed(logs))]:
        if len(runs) >= COMMAND_RUNS_PLAIN:
            break
        kept.add(path.name)
        try:
            runs.update(_RUN.findall(path.read_bytes()))
        except OSError:
            continue
    return kept
