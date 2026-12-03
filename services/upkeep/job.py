"""The silent daily check: Doctor's cheap look first, the repair process only when Doctor says it's needed."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

from services.doctor import storage_shape as shape
from services.periodic import run_forever
from services.storage.paths import quirq_state_dir
from utils import commands

log = logging.getLogger(__name__)

NAME = "storage upkeep"
FIRST_S = 15 * 60
EVERY_S = shape.DAY_S
#: After a run that has more to do; any other ending waits for the next day.
AGAIN_S = 3600
MORE = ("enough for one run", "the machine is busy")
REPO = Path(__file__).resolve().parents[2]

_next_s = float(EVERY_S)


def enabled() -> bool:
    return (os.getenv("QUIRQ_UPKEEP", "") or "").strip().lower() not in ("off", "false", "0")


async def tick() -> None:
    global _next_s
    _next_s = EVERY_S
    if not await asyncio.to_thread(shape.needed, quirq_state_dir(), time.time()):
        return
    idle_io = [ionice, "-c3"] if (ionice := shutil.which("ionice")) else []
    # A cancelled run stops its process, which is safe at any point: every log is whole in one form.
    result = await commands.run([*idle_io, sys.executable, "-m", "services.upkeep.repair", "--parent", str(os.getpid())],
                                cwd=REPO, log_label=NAME, separate_stderr=True)
    if not result.ok:
        raise RuntimeError(f"the repair process ended with {result.returncode}: {result.stderr.strip()[-300:]}")
    entry = json.loads(result.output.strip().rsplit("\n", 1)[-1])
    if entry is None:
        return
    if entry["ended"] in MORE:
        _next_s = AGAIN_S
    log.info("storage upkeep: %s; %d log(s) deduplicated, %d packed, %d bytes saved in %s s%s", entry["ended"],
             entry["deduped"], entry["packed"], entry["bytes_saved"], entry["seconds"],
             f"; {len(entry['problems'])} problem(s): {entry['problems'][:3]}" if entry["problems"] else "")


async def run() -> None:
    await run_forever(NAME, tick, interval_s=lambda: _next_s, startup_delay_s=FIRST_S, enabled=enabled, logger=log)
