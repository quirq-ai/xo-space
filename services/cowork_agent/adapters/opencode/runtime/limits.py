"""OpenCode's plan usage, read with no model call: the Console's Go allowance and budgets from OpenCode's own API."""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import lifecycle
from services.cowork_agent.adapters.opencode.runtime.config import standalone_env
from services.timestamps import iso
from utils.commands import run

ROUTE = "/api/experimental/usage/limits"
TIMEOUT_S = 30
GO_METERS = ("rolling", "weekly", "monthly")


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _at(millis: Any) -> str | None:
    value = _number(millis)
    return iso(datetime.fromtimestamp(value / 1000, timezone.utc)) if value else None


def _meter(name: str, meter: Any) -> c.UsageWindow | None:
    if not isinstance(meter, dict) or (percent := _number(meter.get("percent"))) is None:
        return None
    return c.UsageWindow(name=name, status="limited" if meter.get("limited") is True else "ok",
                         utilization=min(1.0, max(0.0, percent / 100)), resets_at=_at(meter.get("resetsAt")))


def _budget(budget: Any) -> c.UsageWindow | None:
    if not isinstance(budget, dict) or not isinstance(budget.get("id"), str):
        return None
    limit, spent = _number(budget.get("limit")), _number(budget.get("spent"))
    if not limit or spent is None:
        return None
    return c.UsageWindow(name=f"budget:{budget['id']}", status="limited" if spent >= limit else "ok",
                         utilization=min(1.0, max(0.0, spent / limit)), resets_at=_at(budget.get("resetsAt")))


def snapshot(data: Any, account: str) -> c.UsageSnapshot:
    # OpenCode answers null when no OpenCode account is signed in
    workspace = data.get("workspace") if isinstance(data, dict) else None
    if not isinstance(workspace, dict) or not isinstance(workspace.get("id"), str):
        raise c.RuntimeFailure("auth_required", "OpenCode isn't signed in to an OpenCode account: there is no usage to read")
    go = data.get("go")
    windows = [*(_meter(name, go.get(name)) for name in GO_METERS if isinstance(go, dict)),
               *(_budget(budget) for budget in data.get("budgets") or () if isinstance(data.get("budgets"), list))]
    return c.UsageSnapshot(windows=tuple(w for w in windows if w), plan="go" if isinstance(go, dict) else None,
                           account=account,
                           updated_at=iso(datetime.now(timezone.utc)), source="measured")


async def read(binary: str) -> c.UsageSnapshot:
    account = await asyncio.to_thread(lifecycle.account)
    if not account:
        raise c.RuntimeFailure("auth_required", "OpenCode isn't signed in to an OpenCode account: there is no usage to read")
    with tempfile.TemporaryDirectory(prefix="xo-opencode-usage-") as root:
        env = await asyncio.to_thread(standalone_env, Path(root))
        (Path(root) / "work").mkdir()
        done = await run([binary, "--standalone", "api", "GET", ROUTE], cwd=Path(root) / "work", env=env,
                         timeout=TIMEOUT_S, separate_stderr=True, log_output=False)
    if not done.ok:
        raise c.RuntimeFailure("timeout" if done.timed_out else "protocol",
                               f"OpenCode's usage couldn't be read (exit {done.returncode})", retryable=True)
    try:
        body = json.loads(done.output)
    except ValueError as error:
        raise c.RuntimeFailure("protocol", "OpenCode's usage answer wasn't JSON", retryable=True) from error
    if account != await asyncio.to_thread(lifecycle.account):
        raise c.RuntimeFailure("auth_required", "OpenCode account changed during the usage read", retryable=True)
    return snapshot(body.get("data") if isinstance(body, dict) else None, account)
