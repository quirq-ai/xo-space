import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from services.cowork_agent.adapters.opencode import lifecycle
from services.cowork_agent.adapters.opencode.lifecycle import logins

MANIFEST = Path(__file__).parents[1] / "config/agents/opencode/manifest.json"


@pytest.fixture
def data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("OPENCODE_DISABLE_FREE_MODELS", raising=False)
    return tmp_path


def make_db(data_home, rows=()):
    (data_home / "opencode").mkdir()
    db = sqlite3.connect(data_home / "opencode" / "opencode.db")
    db.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, label TEXT, value TEXT, connector_id TEXT,"
               " method_id TEXT, active INTEGER, time_created INTEGER, time_updated INTEGER)")
    db.executemany("INSERT INTO credential (id, integration_id, label, value, method_id, active)"
                   " VALUES (?, ?, ?, 'SECRET', ?, ?)", rows)
    db.commit()
    db.close()


def test_db_path_follows_xdg(data_home, monkeypatch):
    assert logins.db_path() == data_home / "opencode" / "opencode.db"
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(data_home))
    assert logins.db_path() == data_home / ".local/share/opencode/opencode.db"


def test_active_logins_never_reads_value(data_home, monkeypatch):
    make_db(data_home, [("c1", "opencode", "Team", "device", 1), ("c2", "openai", "Old", "key", 0)])
    statements, uris = [], []
    real = sqlite3.connect

    def spy(target, **kwargs):
        uris.append(target)
        db = real(target, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(logins.sqlite3, "connect", spy)
    assert logins.active_logins() == [logins.Login("c1", "opencode", "device", "Team")]
    assert statements and not any("value" in s.lower() for s in statements)
    assert "mode=ro" in uris[0]


def test_one_state_read_opens_the_database_once(data_home, monkeypatch):
    make_db(data_home, [("c1", "opencode", "Team", "device", 1)])
    monkeypatch.setenv("OPENCODE_DISABLE_FREE_MODELS", "1")
    opened, real = [], sqlite3.connect
    monkeypatch.setattr(logins.sqlite3, "connect", lambda *args, **kwargs: (opened.append(args), real(*args, **kwargs))[1])
    assert lifecycle.logged_in() and lifecycle.account().startswith("opencode:") and lifecycle.workspace() == "Team"
    assert len(opened) == 1
    path = data_home / "opencode" / "opencode.db"
    db = real(path)
    db.execute("UPDATE credential SET label = 'Other'")
    db.commit()
    db.close()
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000))     # a coarse clock can't hide it
    assert lifecycle.workspace() == "Other" and len(opened) == 2


def test_a_failed_login_read_is_tried_again_not_kept(data_home, monkeypatch):
    make_db(data_home, [("c1", "opencode", "Team", "device", 1)])
    real = sqlite3.connect

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(logins.sqlite3, "connect", busy)
    assert logins.active_logins() == []
    monkeypatch.setattr(logins.sqlite3, "connect", real)
    assert logins.active_logins() == [logins.Login("c1", "opencode", "device", "Team")]


def test_missing_db_is_no_login(data_home):
    assert logins.active_logins() == []
    assert not lifecycle.landed()
    assert lifecycle.account() is None


def test_free_models_count_as_usable(data_home, monkeypatch):
    assert lifecycle.logged_in()
    monkeypatch.setenv("OPENCODE_DISABLE_FREE_MODELS", "1")
    assert not lifecycle.logged_in()
    make_db(data_home, [("c1", "opencode", "Team", "device", 1)])
    assert lifecycle.logged_in() and lifecycle.landed() and lifecycle.account().startswith("opencode:")


def test_the_workspace_is_the_console_logins_label(data_home):
    assert lifecycle.workspace() is None
    make_db(data_home, [("c1", "opencode", "Personal", None, 1), ("c2", "openai", "Work", None, 1)])
    assert lifecycle.workspace() == "Personal"
    assert lifecycle.SPEC.workspace is lifecycle.workspace


@pytest.mark.parametrize("label", ["OpenCode", "OpenCode 2", "opencode"])
def test_a_label_opencode_named_after_itself_is_no_workspace(data_home, label):
    make_db(data_home, [("c1", "opencode", label, None, 1)])
    assert lifecycle.account() != label and lifecycle.workspace() is None


def test_sign_in_is_a_device_code_relogin():
    sign_in = lifecycle.SPEC.sign_in
    assert sign_in.style == "device_code" and sign_in.relogin
    assert sign_in.argv == ("--standalone", "auth", "login", "opencode", "--method", "device")
    assert sign_in.landed is lifecycle.landed


def test_auth_url_from_device_line():
    line = "●  https://opencode.ai/console/device?user_code=AB-CD&client_id=opencode-cli"
    assert lifecycle.auth_url(line) == "https://opencode.ai/console/device?user_code=AB-CD&client_id=opencode-cli"
    assert lifecycle.auth_url("●  Enter code: AB-CD") is None


def test_manifest_has_no_provider_keys_or_sign_out():
    # sign-out names each login by id, so the lifecycle supplies it (lifecycle.command), not the manifest
    manifest = json.loads(MANIFEST.read_text())
    assert "secrets" not in manifest.get("runtime_setup", {})
    assert "sign_out" not in manifest["lifecycle"]


def test_sign_out_removes_every_saved_login_by_id(data_home, tmp_path):
    from services.runtime_lifecycle import registry
    assert registry.get("opencode").command("sign_out") is None          # nothing saved: no action
    make_db(data_home, [("c1", "opencode", "Team", "device", 1), ("c2", "openrouter", "Old", "key", 0)])
    entry = registry.get("opencode").command("sign_out")
    assert entry is not None
    calls, cli = tmp_path / "calls", tmp_path / "fake-opencode"
    cli.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    cli.chmod(0o755)
    argv = [str(cli) if part == "{binary}" else part for part in entry["command"]]
    assert subprocess.run(argv, timeout=10).returncode == 0
    assert calls.read_text().splitlines() == ["--standalone auth logout opencode c1",
                                              "--standalone auth logout openrouter c2"]


def test_a_data_dir_with_question_mark_and_hash_still_reads(tmp_path, monkeypatch):
    odd = tmp_path / "a?b#c"
    odd.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(odd))
    make_db(odd, [("c1", "opencode", "Team", "device", 1)])
    assert logins.active_logins() == [logins.Login("c1", "opencode", "device", "Team")]


def test_opencode_as_the_space_agent_keeps_data_secrets_and_its_skills_home():
    from services.cowork_agent.registry.agent_registry import get_agent
    from services.xo_manifest import build_static_manifest
    built = build_static_manifest("opencode")
    assert built["data"]["enabled"] and built["secrets"]["enabled"]
    manifest = get_agent("opencode")
    assert manifest.raw["precreate_home_for_skills"] and manifest.model_capabilities == {"function_calling": True}
