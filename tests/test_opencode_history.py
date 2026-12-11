import sqlite3
import time

import pytest

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import history
from tests.fakes.opencode import db as fake


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    return tmp_path


def failure(call) -> c.RuntimeFailure:
    with pytest.raises(c.RuntimeFailure) as caught:
        call()
    return caught.value


def test_lists_roots_newest_first(home):
    db = fake.create(home)
    fake.add_session(db, "ses_old", directory="/a", title="Old", updated=fake.T0)
    fake.add_session(db, "ses_new", directory="/b", title="New", updated=fake.T0 + 2000)
    fake.add_session(db, "ses_kid", parent="ses_new", directory="/b", updated=fake.T0 + 9000)
    db.commit()
    db.close()
    listed = history.sessions(cwd=None, limit=10)
    assert [s.native_id for s in listed] == ["ses_new", "ses_old"]
    assert listed[0] == c.SessionInfo(native_id="ses_new", cwd="/b", title="New", updated_at="2026-12-10T04:18:22Z")
    assert [s.native_id for s in history.sessions(cwd="/a", limit=10)] == ["ses_old"]
    assert len(history.sessions(cwd=None, limit=1)) == 1


def test_runs_include_grandchildren(home):
    db = fake.create(home)
    fake.add_session(db, "ses_root")
    fake.add_session(db, "ses_a", parent="ses_root", title="x" * 200, updated=fake.T0 + 1)
    fake.add_session(db, "ses_b", parent="ses_a", title="grandchild", updated=fake.T0 + 2)
    db.commit()
    db.close()
    runs = history.runs("ses_root")
    assert [(r.run_id, r.parent_run_id, r.depth) for r in runs] == [("ses_a", None, 1), ("ses_b", "ses_a", 2)]
    assert all(r.kind == "subagent" and r.background for r in runs)
    assert runs[0].title == "x" * 80 and runs[1].title == "grandchild"


def test_decodes_every_part_kind(home):
    native, child = fake.write_session(home, with_child=True)
    page = history.page(native, after=None, limit=50)
    assert [(i.type, i.text) for i in page.items if i.type in ("input", "text", "thinking", "other")] == [
        ("input", "run it"), ("thinking", "thinking about it"), ("text", "all done"),
        ("other", "step-finish")]
    call, result, bad_call, bad_result = [i for i in page.items if i.type in ("tool_call", "tool_result")]
    assert (call.call_id, call.tool, call.kind, call.title, call.target) == ("call_1", "shell", "command", "Say hi", "echo hi")
    assert (result.call_id, result.status, result.text) == ("call_1", "ok", "hi\n")
    assert (bad_call.kind, bad_call.target) == ("read", "/nope")
    assert (bad_result.status, bad_result.text) == ("error", "not found")
    assert len({i.id for i in page.items}) == len(page.items)
    assert page == history.page(native, after=None, limit=50)
    assert history.page(child, after=None, limit=50).items[0].text == "do the child task"


def test_pages_resume_at_the_cursor(home):
    native, _ = fake.write_session(home, with_child=False)
    first = history.page(native, after=None, limit=1)
    assert first.next and first.next.startswith(f"{native}:")
    rest = history.page(native, after=first.next, limit=50)
    whole = history.page(native, after=None, limit=50)
    assert first.items + rest.items == whole.items and rest.next is None


def test_bad_cursor_and_unknown_id(home):
    native, _ = fake.write_session(home, with_child=False)
    for after in ("garbage", f"{native}:x", f"{native}:²", "ses_other:1"):
        error = failure(lambda: history.page(native, after=after, limit=5))
        assert (error.code, error.message) == ("protocol", "Invalid transcript cursor")
    assert failure(lambda: history.page("ses_none", after=None, limit=5)).code == "session_not_found"


def test_reads_while_a_writer_holds_the_db(home):
    native, _ = fake.write_session(home, with_child=False)
    writer = sqlite3.connect(fake.path_in(home), isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE session_v2 SET title = 'held'")
    started = time.monotonic()
    assert history.sessions(cwd=None, limit=5)[0].title == "Fix the build"
    assert history.page(native, after=None, limit=5).items
    assert time.monotonic() - started < 1
    writer.execute("ROLLBACK")
    writer.close()


def test_missing_db_is_empty(home):
    assert history.sessions(cwd=None, limit=5) == [] and history.runs("ses_x") == []
    assert failure(lambda: history.page("ses_x", after=None, limit=5)).code == "session_not_found"


def test_idle_messages_produce_no_items(home):
    native, _ = fake.write_session(home, with_child=False)
    assert "idle" not in [i.text for i in history.page(native, after=None, limit=50).items]


def test_pages_follow_seq_not_rowid(home):
    db = fake.create(home)
    fake.add_session(db, "ses_a")
    for seq in (3, 1, 2):
        fake.add_message(db, "ses_a", f"msg_{seq}", "user", seq, {"text": f"m{seq}"})
    db.commit()
    db.close()
    first = history.page("ses_a", after=None, limit=1)
    assert first.next == "ses_a:1"
    second = history.page("ses_a", after=first.next, limit=1)
    third = history.page("ses_a", after=second.next, limit=1)
    assert [p.items[0].text for p in (first, second, third)] == ["m1", "m2", "m3"] and third.next is None


def test_a_blob_that_does_not_decode_becomes_other(home):
    db = fake.create(home)
    fake.add_session(db, "ses_a")
    fake.add_message(db, "ses_a", "msg_1", "assistant", 1, {"content": []}, [{"type": "text", "text": "fine"}])
    db.execute("UPDATE session_part SET data = '{broken'")
    fake.add_message(db, "ses_a", "msg_2", "user", 2, {})
    db.execute("UPDATE session_message SET data = 'nope' WHERE id = 'msg_2'")
    db.commit()
    db.close()
    assert [(i.type, i.text) for i in history.page("ses_a", after=None, limit=5).items] == [("other", "text"), ("other", "user")]


def test_sqlite_errors_become_protocol_failures(home):
    fake.path_in(home).parent.mkdir(parents=True)
    fake.path_in(home).write_bytes(b"not a database" * 100)
    error = failure(lambda: history.sessions(cwd=None, limit=5))
    assert (error.code, error.retryable) == ("protocol", False)
    assert failure(lambda: history.page("ses_a", after=None, limit=5)).code == "protocol"


def test_a_busy_database_is_retryable(home, monkeypatch):
    fake.write_session(home, with_child=False)

    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(history.sqlite3, "connect", busy)
    assert failure(lambda: history.sessions(cwd=None, limit=5)).retryable


def test_a_data_dir_with_question_mark_and_hash_still_reads(tmp_path, monkeypatch):
    odd = tmp_path / "a?b#c"
    monkeypatch.setenv("XDG_DATA_HOME", str(odd))
    db = fake.create(odd)
    fake.add_session(db, "ses_one", directory="/a", title="One", updated=fake.T0)
    db.commit()
    db.close()
    assert [s.native_id for s in history.sessions(cwd=None, limit=10)] == ["ses_one"]
