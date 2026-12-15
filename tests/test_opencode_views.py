import json
from pathlib import Path

import pytest

from services.cowork_agent.acp import history as acp_history
from services.cowork_agent.adapters.opencode import session_prompts, sessions, skill_roots, visualizer_source
from services.cowork_agent.visualizer.ingest import events
from services.cowork_agent.visualizer.ingest.jsonl_tail import OffsetStore
from tests.fakes.opencode import db as fake


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(visualizer_source, "_old_cursors_file", lambda: tmp_path / "opencode-offsets.json")
    return tmp_path / "data"


def source(home):
    return visualizer_source.Source(offsets=OffsetStore(home.parent / "offsets.json"))


def test_sessions_resolve_and_read_the_db(home):
    fake.write_session(home, with_child=False)
    assert sessions.USES_PROJECT_SESSIONS is True
    assert sessions.owns_session(fake.ROOT) and not sessions.owns_session("ses_other")
    assert sessions.resolve_native_file({"nativeSessionId": fake.ROOT}, "xo-id") == fake.path_in(home)
    assert sessions.resolve_native_file({}, "ses_other") is None
    messages = sessions.get_messages(fake.ROOT)
    assert [m["data"]["role"] for m in messages] == ["user", "assistant"]
    assert [p["data"].get("text") for p in messages[0]["parts"]] == ["run it"]
    tool = next(p["data"] for p in messages[1]["parts"] if p["data"]["type"] == "tool")
    assert (tool["tool"], tool["state"]["status"], tool["state"]["output"]) == ("shell", "completed", "hi\n")


def test_session_prompts_read_the_db(home):
    fake.write_session(home, with_child=False)
    found = session_prompts.collect_session_prompts(fake.ROOT)
    assert found["source"] == {"id": "opencode", "label": "OpenCode"}
    assert [(p["text"], p["responses"], p["tool_uses"]) for p in found["prompts"]] == [("run it", 1, 2)]
    with pytest.raises(FileNotFoundError):
        session_prompts.collect_session_prompts("ses_other")


def test_skill_roots_follow_the_folders_opencode_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    project = tmp_path / "proj"
    assert skill_roots.LABEL == "OpenCode"
    assert skill_roots.roots(project) == [
        (project / ".opencode" / "skills", "project"), (project / ".claude" / "skills", "project"),
        (project / ".agents" / "skills", "project"),
        (tmp_path / ".config" / "opencode" / "skills", "user"), (tmp_path / ".claude" / "skills", "user")]
    assert skill_roots.roots(None) == skill_roots.roots(project)[3:]


@pytest.fixture
def indexed(monkeypatch):
    rows = [("work", "k", {"nativeSessionId": fake.ROOT})]
    monkeypatch.setattr(acp_history, "iter_sessionslist_rows", lambda backend: iter(rows))
    monkeypatch.setattr(acp_history, "xo_projects_root", lambda: Path("/"))
    return rows


def test_visualizer_sees_a_new_part(home, indexed):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT, title="t")
    fake.add_session(db, "ses_stranger", title="not in XO")
    fake.add_message(db, fake.ROOT, "msg_1", "user", 1, {"text": "go"})
    fake.add_message(db, "ses_stranger", "msg_s", "user", 1, {"text": "hidden"})
    fake.add_message(db, fake.ROOT, "msg_2", "assistant", 2, {"content": []}, [
        {"type": "text", "text": "ok"},
        fake.tool_part("call_1", "write", "completed", {"filePath": "/work/new.txt"}, "done"),
        fake.tool_part("call_2", "write", "completed", {"filePath": "/elsewhere/x"}, "done")])
    db.commit()
    feed = source(home)
    assert feed.name == "opencode" and feed.poll_presence() == []
    seen = list(feed.poll_events())
    assert [type(e) for e in seen] == [events.SessionFirstSeen, events.MessageObserved, events.MessageObserved,
                                       events.ToolUseObserved, events.FileTouched, events.ToolUseObserved]
    assert seen[0].cwd == "/work" and seen[0].project_id == "work"
    assert [e.role for e in seen if isinstance(e, events.MessageObserved)] == ["user", "assistant"]
    assert seen[4].relative_path == "new.txt" and seen[4].created is True
    assert list(feed.poll_events()) == []
    fake.add_message(db, fake.ROOT, "msg_3", "assistant", 3, {"content": []}, [{"type": "text", "text": "more"}])
    db.commit()
    assert [type(e) for e in feed.poll_events()] == [events.MessageObserved]
    assert list(source(home).poll_events()) == []
    db.close()


def test_a_session_indexed_later_replays_from_its_start(home, monkeypatch):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT)
    fake.add_message(db, fake.ROOT, "msg_1", "user", 1, {"text": "go"})
    fake.add_message(db, fake.ROOT, "msg_2", "assistant", 2, {"content": []}, [
        fake.tool_part("call_1", "shell", "completed", {"command": "ls"}, "x")])
    db.commit()
    rows = []
    monkeypatch.setattr(acp_history, "iter_sessionslist_rows", lambda backend: iter(rows))
    feed = source(home)
    assert list(feed.poll_events()) == []
    rows.append(("work", "k", {"nativeSessionId": fake.ROOT}))
    assert [type(e) for e in feed.poll_events()] == [events.SessionFirstSeen, events.MessageObserved,
                                                     events.ToolUseObserved]
    db.close()


def test_a_backlog_past_one_batch_is_read_on_without_a_new_write(home, indexed, monkeypatch):
    monkeypatch.setattr(visualizer_source, "BATCH", 1)
    db = fake.create(home)
    fake.add_session(db, fake.ROOT)
    for n in (1, 2, 3):
        fake.add_message(db, fake.ROOT, f"msg_{n}", "user", n, {"text": "go"})
    db.commit()
    from unittest.mock import patch

    indexed.append(("work", "k2", {"nativeSessionId": "quiet"}))
    fake.add_session(db, "quiet")
    db.commit()
    feed = source(home)
    read = []
    with patch.object(visualizer_source.history, "connect", wraps=visualizer_source.history.connect) as connects:
        for _ in range(4):
            list(feed.poll_events())
            read.append(feed.offsets.cursor(f"opencode/{fake.ROOT}")[2])
        assert connects.call_count == 4
    assert read == [1, 2, 3, 3]
    db.close()


def test_a_tool_updated_in_place_is_reported_once_with_its_target(home, indexed):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT)
    fake.add_message(db, fake.ROOT, "msg_2", "assistant", 2, {"content": []}, [
        fake.tool_part("call_1", "write", "pending", {})])
    db.commit()
    feed = source(home)
    assert list(feed.poll_events()) == []
    done = fake.tool_part("call_1", "write", "completed", {"filePath": "/work/new.txt"}, "ok")
    db.execute("UPDATE session_part SET data = ?, time_updated = time_updated + 5", (json.dumps(done),))
    db.commit()
    seen = list(feed.poll_events())
    assert [type(e) for e in seen] == [events.SessionFirstSeen, events.ToolUseObserved, events.FileTouched]
    assert seen[2].relative_path == "new.txt"
    assert list(feed.poll_events()) == []
    db.close()


def test_a_busy_db_yields_nothing_and_loses_nothing(home, indexed, caplog):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT)
    fake.add_message(db, fake.ROOT, "msg_1", "user", 1, {"text": "go"})
    db.commit()
    db.execute("PRAGMA locking_mode=EXCLUSIVE")
    db.execute("INSERT INTO credential (id) VALUES ('lock')")
    db.commit()
    feed = source(home)
    assert list(feed.poll_events()) == []
    assert "opencode activity" in caplog.text
    db.close()
    assert [type(e) for e in feed.poll_events()] == [events.SessionFirstSeen, events.MessageObserved]


def test_the_old_cursors_move_once_into_the_shared_store(home, indexed):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT)
    fake.add_message(db, fake.ROOT, "msg_1", "user", 1, {"text": "go"})
    db.commit()
    old = home.parent / "opencode-offsets.json"
    old.write_text(json.dumps({fake.ROOT: [fake.T0 + 1, 0, 1], "ses_bad": ["x"]}))
    feed = source(home)
    assert not old.exists() and json.loads(old.with_name("opencode-offsets.json.moved").read_text())[fake.ROOT] == [fake.T0 + 1, 0, 1]
    moved = json.loads((home.parent / "offsets.json").read_text())["cursors"]
    assert moved == {f"opencode/{fake.ROOT}": [fake.T0 + 1, 0, 1]}
    assert list(feed.poll_events()) == []
    db.close()
