"""Settings > Updates in the coworker UI: check the installed xo-space and
xo-coworker against a branch of their GitHub repositories, and update both.

The installs are the workspace image's copies in ``/opt``. Whether one is
up to date is measured, never remembered: its files are compared with the
branch head's (``git_safe.files_differ_from``), so the answer holds however
the files got there. An update is ``runner.sh`` beside this file: it
downloads and builds first, then copies into ``/opt``, checks the copy the
same way, and restarts both servers the way the workspace's startup script
does. It runs in its own session, so it outlives the backend it restarts,
and one at a time (a lock in the runs folder). There is no rollback:
``/opt`` is rebuilt from the image whenever the space restarts, so a
restart puts the shipped version back.

GitHub is read only when someone asks (a check or an update); nothing here
runs in the background. Each run keeps its ``state.json`` (phase, message)
and ``log`` under ``<state root>/updates/runs/<run_id>/``.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path

from services.errors import ServiceError
from services.git_safe import GitFailed, files_differ_from, ls_remote_heads
from utils.commands import spawn_detached
from utils.runtime_env import quirq_state_dir

SPACE_REPO = "https://github.com/quirq-ai/xo-space.git"
COWORKER_REPO = "https://github.com/sharmasuraj0123/xo-coworker.git"
SPACE_DIR = Path("/opt/xo-space")
COWORKER_DIR = Path("/opt/xo-cowork/frontend")
RUNNER = Path(__file__).resolve().parent / "runner.sh"
#: Run folders kept; older ones are removed when an update starts.
KEEP_RUNS = 10
_NAMES = {"space": "xo-space", "coworker": "xo-coworker"}
_DONE = frozenset({"ok", "failed"})


def _repos() -> dict[str, tuple[str, Path]]:
    """Each repository's remote and install folder (read when called, so tests can move them)."""
    return {"space": (SPACE_REPO, SPACE_DIR), "coworker": (COWORKER_REPO, COWORKER_DIR)}


def _runs_dir() -> Path:
    return quirq_state_dir() / "updates" / "runs"


async def _github(what):
    """Await a GitHub read; its failure as ``github_unreachable`` (502)."""
    try:
        return await what
    except GitFailed as exc:
        raise ServiceError("github_unreachable", f"Couldn't read from GitHub ({exc.message}). "
                                                 "Check the internet connection and try again.", status=502) from exc


def running() -> bool:
    """Whether an update holds the runs' lock now."""
    lock = _runs_dir() / "lock"
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


async def _heads() -> dict[str, dict[str, str]]:
    repos = _repos()
    found = await _github(asyncio.gather(*(ls_remote_heads(url) for url, _ in repos.values())))
    return dict(zip(repos, found))


async def status(space_branch: str = "main", coworker_branch: str = "main") -> dict:
    """Per repository: the chosen branch's latest commit, how many of its
    files the install doesn't hold exactly (``changed_files``),
    ``update_available`` and the branches to choose from. ``latest`` is None
    for a branch the repository doesn't have."""
    heads, repos = await _heads(), _repos()
    chosen = {"space": space_branch, "coworker": coworker_branch}
    measured = await _github(asyncio.gather(*(
        files_differ_from(url, chosen[key], folder) for key, (url, folder) in repos.items()
        if chosen[key] in heads[key])))
    differ = dict(zip((key for key in repos if chosen[key] in heads[key]), measured))
    answer: dict = {}
    for key, branch in chosen.items():
        latest, changed = differ.get(key, (None, []))
        answer[key] = {"branch": branch, "latest": latest, "changed_files": len(changed),
                       "update_available": latest is not None and bool(changed), "branches": sorted(heads[key])}
    answer["update_available"] = answer["space"]["update_available"] or answer["coworker"]["update_available"]
    answer["running"] = running()
    return answer


async def apply(space_branch: str = "main", coworker_branch: str = "main", reinstall: bool = False) -> str:
    """Start an update of both repositories to these branches; the run's id.
    ``reinstall`` installs both even where nothing differs.
    ``update_running`` (409) while one runs, ``unknown_branch`` (422) for a
    branch its repository doesn't have, ``github_unreachable`` (502)."""
    if running():
        raise ServiceError("update_running", "An update is already running.", status=409)
    heads = await _heads()
    for key, branch in (("space", space_branch), ("coworker", coworker_branch)):
        if branch not in heads[key]:
            raise ServiceError("unknown_branch", f"{_NAMES[key]} has no branch {branch!r}.", status=422)
    runs = _runs_dir()
    runs.mkdir(parents=True, exist_ok=True)
    _prune(runs)
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    env = {**os.environ, "XO_UPDATE_SPACE_REPO": SPACE_REPO, "XO_UPDATE_COWORK_REPO": COWORKER_REPO,
           "XO_UPDATE_SPACE_DIR": str(SPACE_DIR), "XO_UPDATE_COWORK_DIR": str(COWORKER_DIR)}
    argv = ["bash", str(RUNNER), str(runs / run_id), space_branch, coworker_branch]
    started = spawn_detached(argv + ["reinstall"] if reinstall else argv, cwd=runs, env=env)
    if not started.ok:
        raise ServiceError("update_not_started", f"The update couldn't start: {started.output}", status=500)
    return run_id


def _prune(runs: Path) -> None:
    """Remove all but the newest ``KEEP_RUNS - 1`` runs, making room for the one starting."""
    for old in sorted(p for p in runs.iterdir() if p.is_dir())[: -(KEEP_RUNS - 1)]:
        shutil.rmtree(old, ignore_errors=True)


def latest_run() -> dict | None:
    """The newest run's ``{run_id, phase, message, at}``; None when there
    has been none. ``starting`` until the runner writes its first state; a
    run that stopped mid-way (killed, or the space restarted) is ``failed``."""
    runs = _runs_dir()
    folders = sorted(p for p in runs.iterdir() if p.is_dir()) if runs.is_dir() else []
    if not folders:
        return None
    run = folders[-1]
    try:
        state = json.loads((run / "state.json").read_text())
    except (OSError, ValueError):
        return {"run_id": run.name, "phase": "starting", "message": "Starting the update", "at": None}
    answer = {"run_id": run.name, "phase": state.get("phase"), "message": state.get("message"), "at": state.get("at")}
    if answer["phase"] not in _DONE and not running():
        answer.update(phase="failed", message=f"The update stopped unexpectedly (last step: {answer['message']}). "
                                              "Restart the space to go back to the installed version.")
    return answer
