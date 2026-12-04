"""Settings > Updates in the coworker UI: check the installed xo-space and
xo-coworker against a branch of their GitHub repositories, and update both.

The installed versions are the workspace image's copies in ``/opt``. An
update is ``runner.sh`` beside this file: it downloads and builds first,
then copies into ``/opt`` and restarts both servers the way the workspace's
startup script does. What each install runs is recorded beside its files
(``.xo-install``), written by the update the moment that install changes;
``/opt`` itself is root's, so the image's ``/opt/BUILD_INFO`` is only read,
as the fallback for an install no update has touched. It runs in its own session, so it outlives the backend it
restarts, and one at a time (a lock in the runs folder). There is no
rollback: ``/opt`` is rebuilt from the image whenever the space restarts,
so a restart puts the shipped version back.

GitHub is read only when someone asks (a check or an update); nothing here
runs in the background. Each run keeps its ``state.json`` (phase, message)
and ``log`` under ``<state root>/updates/runs/<run_id>/``.
"""

from __future__ import annotations

import asyncio
import configparser
import fcntl
import json
import os
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path

from services.errors import ServiceError
from services.git_safe import GitFailed, ls_remote_heads
from utils.commands import spawn_detached
from utils.runtime_env import quirq_state_dir

SPACE_REPO = "https://github.com/quirq-ai/xo-space.git"
COWORKER_REPO = "https://github.com/sharmasuraj0123/xo-coworker.git"
BUILD_INFO = Path("/opt/BUILD_INFO")
SPACE_DIR = Path("/opt/xo-space")
COWORKER_DIR = Path("/opt/xo-cowork/frontend")
#: The file in each install's folder where an update records its branch and commit.
RECORD = ".xo-install"
RUNNER = Path(__file__).resolve().parent / "runner.sh"
#: Run folders kept; older ones are removed when an update starts.
KEEP_RUNS = 10
#: What each repository is called: in BUILD_INFO's sections and in the answers.
_REPOS = {"space": ("xo-space", SPACE_REPO), "coworker": ("xo-coworker", COWORKER_REPO)}


def _install_dirs() -> dict[str, Path]:
    return {"space": SPACE_DIR, "coworker": COWORKER_DIR}
_DONE = frozenset({"ok", "failed"})


def _runs_dir() -> Path:
    return quirq_state_dir() / "updates" / "runs"


def installed() -> dict[str, dict[str, str | None]]:
    """What each install runs: ``{branch, commit, updated_at}``. An update's
    record in the install's folder first; else the image's BUILD_INFO
    (``updated_at`` None); None for what neither says."""
    info = configparser.ConfigParser()
    try:
        info.read_string(BUILD_INFO.read_text())
    except (OSError, configparser.Error):
        pass
    found = {}
    for key, (section, _) in _REPOS.items():
        found[key] = _recorded(_install_dirs()[key] / RECORD) or {
            "branch": info.get(section, "branch", fallback=None),
            "commit": info.get(section, "commit", fallback=None),
            "updated_at": None}
    return found


def _recorded(path: Path) -> dict[str, str | None] | None:
    """An update's record of an install, or None when there is none or it is unreadable."""
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not all(isinstance(record.get(k), str) for k in ("branch", "commit")):
        return None
    updated_at = record.get("updated_at")
    return {"branch": record["branch"], "commit": record["commit"],
            "updated_at": updated_at if isinstance(updated_at, str) else None}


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
    keys = list(_REPOS)
    try:
        found = await asyncio.gather(*(ls_remote_heads(_REPOS[key][1]) for key in keys))
    except GitFailed as exc:
        raise ServiceError("github_unreachable", f"Couldn't read the branches from GitHub ({exc.message}). "
                                                 "Check the internet connection and try again.", status=502) from exc
    return dict(zip(keys, found))


async def status(space_branch: str = "main", coworker_branch: str = "main") -> dict:
    """Each repository's installed version, the chosen branch's latest
    commit, whether it differs, and the branches to choose from."""
    heads, current = await _heads(), installed()
    answer: dict = {}
    for key, branch in (("space", space_branch), ("coworker", coworker_branch)):
        latest = heads[key].get(branch)
        answer[key] = {"branch": branch, "installed": current[key], "latest": latest,
                       "update_available": latest is not None and latest != current[key]["commit"],
                       "branches": sorted(heads[key])}
    answer["update_available"] = answer["space"]["update_available"] or answer["coworker"]["update_available"]
    answer["running"] = running()
    return answer


async def apply(space_branch: str = "main", coworker_branch: str = "main") -> str:
    """Start an update of both repositories to these branches; the run's id.
    ``update_running`` (409) while one runs, ``unknown_branch`` (422) for a
    branch its repository doesn't have, ``github_unreachable`` (502)."""
    if running():
        raise ServiceError("update_running", "An update is already running.", status=409)
    heads = await _heads()
    for key, branch in (("space", space_branch), ("coworker", coworker_branch)):
        if branch not in heads[key]:
            raise ServiceError("unknown_branch", f"{_REPOS[key][0]} has no branch {branch!r}.", status=422)
    runs = _runs_dir()
    runs.mkdir(parents=True, exist_ok=True)
    _prune(runs)
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    env = {**os.environ, "XO_UPDATE_SPACE_REPO": SPACE_REPO, "XO_UPDATE_COWORK_REPO": COWORKER_REPO,
           "XO_UPDATE_BUILD_INFO": str(BUILD_INFO), "XO_UPDATE_SPACE_DIR": str(SPACE_DIR),
           "XO_UPDATE_COWORK_DIR": str(COWORKER_DIR)}
    started = spawn_detached(["bash", str(RUNNER), str(runs / run_id), space_branch, coworker_branch],
                             cwd=runs, env=env)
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
