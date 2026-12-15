"""OpenCode's plan usage, read model-free from its own usage API (the Go allowance and Console budgets)."""

from __future__ import annotations

import asyncio
import json

import pytest

from services.advisory.runtimes import usage_readers
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode.lifecycle.logins import Login
from services.cowork_agent.adapters.opencode.runtime import OpencodeRuntime
from services.cowork_agent.adapters.opencode.runtime import limits

WORKSPACE = {"id": "org_01TEST", "name": "Personal", "usageURL": "https://opencode.ai/console/org_01TEST"}
RESET = 1797019200000       # 2026-12-11T20:00:00Z


def meter(percent, limited=False):
    return {"percent": percent, "limited": limited, "resetsAt": RESET}


def test_opencode_offers_its_usage_read():
    assert OpencodeRuntime().features().features["usage_read"].support == "native"
    assert "opencode" in usage_readers()


def test_an_account_without_go_or_budgets_has_no_windows():
    # as OpenCode answered live for a Personal workspace
    read = limits.snapshot({"workspace": WORKSPACE, "budgets": []}, "opencode:test")
    assert (read.windows, read.plan, read.source) == ((), None, "measured")
    assert read.account.startswith("opencode:") and "org_01TEST" not in read.account


def test_go_meters_and_budgets_are_windows():
    # the shape from OpenCode's API schema (UsageLimits.Info): no account here has a Go plan or a budget
    read = limits.snapshot({"workspace": WORKSPACE, "go": {"rolling": meter(42.5), "weekly": meter(100, True),
                                                           "monthly": meter(10)},
                            "budgets": [{"id": "bud_1", "limit": 20, "spent": 5, "resetsAt": RESET},
                                        {"id": "bud_2", "limit": 10, "spent": 12, "resetsAt": RESET},
                                        {"id": "bud_3", "limit": 0, "spent": 0, "resetsAt": RESET}]}, "opencode:test")
    assert read.plan == "go"
    assert [(w.name, w.status, w.utilization, w.resets_at) for w in read.windows] == [
        ("rolling", "ok", 0.425, "2026-12-11T20:00:00Z"), ("weekly", "limited", 1.0, "2026-12-11T20:00:00Z"),
        ("monthly", "ok", 0.1, "2026-12-11T20:00:00Z"), ("budget:bud_1", "ok", 0.25, "2026-12-11T20:00:00Z"),
        ("budget:bud_2", "limited", 1.0, "2026-12-11T20:00:00Z")]


def test_no_opencode_account_is_auth_required_and_runs_nothing(monkeypatch):
    with pytest.raises(c.RuntimeFailure) as failed:
        limits.snapshot(None, "opencode:test")
    assert failed.value.code == "auth_required"
    monkeypatch.setattr(limits.lifecycle, "active_logins", lambda: [])
    monkeypatch.setattr(limits, "run", lambda *a, **k: pytest.fail("OpenCode was started"))
    with pytest.raises(c.RuntimeFailure) as failed:
        asyncio.run(limits.read("/bin/false"))
    assert failed.value.code == "auth_required"


def fake_cli(tmp_path, monkeypatch, script):
    binary = tmp_path / "fake-opencode"
    binary.write_text("#!/bin/sh\n" + script)
    binary.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(limits.lifecycle, "active_logins", lambda: [Login("login-abc", "opencode", "device", "Team")])
    return str(binary)


def test_a_read_asks_opencodes_usage_route_on_a_private_server(tmp_path, monkeypatch):
    body = {"location": {"directory": "/x"}, "data": {"workspace": WORKSPACE, "go": {
        "rolling": meter(50), "weekly": meter(1), "monthly": meter(2)}, "budgets": []}}
    binary = fake_cli(tmp_path, monkeypatch, f'echo "$@" > "{tmp_path}/args"\necho "$XDG_CONFIG_HOME" >> "{tmp_path}/args"\n'
                                             f"echo '{json.dumps(body)}'\n")
    monkeypatch.setenv("OPENCODE_CLI_PATH", binary)
    info = asyncio.run(OpencodeRuntime().describe())
    read = asyncio.run(limits.read(binary))
    assert read.account == info.account == limits.lifecycle.SPEC.account()
    assert read.account and "login-abc" not in read.account and limits.lifecycle.workspace() == "Team"
    assert [(w.name, w.utilization) for w in read.windows] == [("rolling", 0.5), ("weekly", 0.01), ("monthly", 0.02)]
    args, config_home = (tmp_path / "args").read_text().splitlines()
    assert args == "--standalone api GET /api/experimental/usage/limits"
    assert not config_home.startswith(str(tmp_path))
    monkeypatch.setattr(limits.lifecycle, "active_logins", lambda: [Login("other", "opencode", "device", "Team")])
    assert asyncio.run(limits.read(binary)).account != read.account


def test_a_failed_or_unreadable_read_is_retryable(tmp_path, monkeypatch):
    for script in ("exit 3\n", "echo not json\n"):
        binary = fake_cli(tmp_path, monkeypatch, script)
        with pytest.raises(c.RuntimeFailure) as failed:
            asyncio.run(limits.read(binary))
        assert failed.value.code == "protocol" and failed.value.retryable, script
    binary = fake_cli(tmp_path, monkeypatch, "echo '{\"location\": {}, \"data\": null}'\n")
    with pytest.raises(c.RuntimeFailure) as failed:
        asyncio.run(limits.read(binary))
    assert failed.value.code == "auth_required"
