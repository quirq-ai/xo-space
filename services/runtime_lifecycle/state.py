"""A runtime's lifecycle state, derived from its binary on PATH,
its local login check and the job XO runs on it, if any."""

from __future__ import annotations

import asyncio
import logging

from services.cowork_agent.registry.agent_registry import installed
from services.runtime_lifecycle import jobs
from services.runtime_lifecycle.registry import ACTIONS, Runtime

log = logging.getLogger(__name__)
_RUNNING = {"install": "installing", "update": "updating", "uninstall": "uninstalling"}
_SAID = ("email", "workspace")             # what the CLI's own login says about who it is, for display


async def state(rt: Runtime, *, version: str | None = None, read_login: bool = True) -> dict:
    """Read the CLI state and available actions off the loop, then overlay the current job."""
    out = await asyncio.to_thread(_local, rt, read_login)
    job = jobs.last(rt.name)
    if job is not None and (job.status == "failed" or (job.status == "running" and job.action in _RUNNING)):
        out.update(state="failed" if job.status == "failed" else _RUNNING[job.action], job=job.id)
    if version is not None:
        note = rt.spec.update_note(version)
        out.update(version=version, needs_update=note is not None, update=note)
    return out


def _local(rt: Runtime, read_login: bool) -> dict:
    is_installed = installed(rt.spec.binary())
    if is_installed and not read_login and not rt.spec.login_polled:
        signed_in, word = None, "checking"
    else:
        signed_in = is_installed and rt.spec.logged_in()
        word = "signed_in" if signed_in else "installed" if is_installed else "not_installed"
    said = {key: _read(rt, key) if signed_in else None for key in _SAID}
    return {"name": rt.name, "state": word, "installed": is_installed, "signed_in": signed_in, **said,
            "actions": [a for a in ACTIONS if rt.command(a)] + (["sign_in"] if rt.spec.sign_in else [])}


def _read(rt: Runtime, key: str) -> str | None:
    try:
        found = getattr(rt.spec, key)()
    except Exception as exc:                # a broken reader leaves it unknown, never the list broken
        log.warning("runtime lifecycle: %s's %s can't be read (%s)", rt.name, key, type(exc).__name__)
        return None
    return found if isinstance(found, str) and found else None
