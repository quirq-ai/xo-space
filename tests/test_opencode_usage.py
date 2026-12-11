import sqlite3

import pytest

from services.cowork_agent.adapters.opencode import usage
from services.telemetry import records
from tests.fakes.opencode import db as fake


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    return tmp_path


def assistant(db, session, id, seq, *, model="big", tokens=None, cost=0.5, completed=True):
    time = {"created": fake.T0, **({"completed": fake.T0 + 1000 * seq} if completed else {})}
    data = {"agent": "build", "model": {"id": model, "providerID": "xo-local"}, "finish": "stop", "cost": cost,
            "tokens": tokens or {"input": 10, "output": 5, "reasoning": 3, "cache": {"read": 7, "write": 2}},
            "time": time, "content": []}
    parts = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}, {"type": "reasoning", "text": "c"}]
    fake.add_message(db, session, id, "assistant", seq, data, parts)


def read_all(path):
    return [record for key in usage.sources(path) for record in usage.read_source(path, key)]


def test_usage_reads_the_db_and_its_wal(home):
    assert usage.READ == "keyed" and usage.RUNTIME["cost"] == "reported"
    assert usage.discover() == []
    fake.write_session(home, with_child=False)
    path = str(fake.path_in(home))
    assert usage.discover() == [path]
    before = usage.stamp(path)
    assert [part[0] for part in before[:2]] == [path, path + "-wal"]
    db = sqlite3.connect(path)
    fake.add_session(db, "ses_more")
    db.commit()
    assert usage.stamp(path) != before
    db.close()


def test_usage_counts_each_message_once(home):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT, directory="/work", title="Root")
    fake.add_session(db, fake.CHILD, parent=fake.ROOT, title="kid")
    fake.add_message(db, fake.ROOT, "msg_u", "user", 1, {"text": "go"})
    assistant(db, fake.ROOT, "msg_a", 2)
    assistant(db, fake.ROOT, "msg_free", 3, tokens={"input": 4, "output": 1, "reasoning": 0, "cache": {}}, cost=None)
    assistant(db, fake.ROOT, "msg_running", 4, completed=False)
    fake.add_message(db, fake.CHILD, "msg_c", "assistant", 1, {"time": {"completed": fake.T0}})
    assistant(db, fake.CHILD, "msg_k", 2, model="small")
    db.commit()
    db.close()
    found = read_all(str(fake.path_in(home)))
    calls = [r for r in found if isinstance(r, records.Call)]
    assert [(c.session, c.id, c.model, c.fresh, c.output, c.cache_read, c.cache_write, c.cost, c.provider)
            for c in sorted(calls, key=lambda c: c.id)] == [
        (fake.ROOT, "msg_a", "big", 10, 8, 7, 2, 0.5, "xo-local"),
        (fake.ROOT, "msg_free", "big", 4, 1, 0, 0, None, "xo-local"),
        (f"{fake.ROOT}/{fake.CHILD}", "msg_k", "small", 10, 8, 7, 2, 0.5, "xo-local")]
    assert [(p.session, p.id) for p in found if isinstance(p, records.Prompt)] == [(fake.ROOT, "msg_u")]
    sessions = {r.session: r for r in found if isinstance(r, records.Session)}
    assert sessions[fake.ROOT].project == "/work" and sessions[f"{fake.ROOT}/{fake.CHILD}"].title == "kid"


def test_usage_stops_at_a_parent_cycle(home):
    db = fake.create(home)
    fake.add_session(db, "ses_a", parent="ses_b")
    fake.add_session(db, "ses_b", parent="ses_a")
    db.commit()
    db.close()
    assert len([r for r in read_all(str(fake.path_in(home))) if isinstance(r, records.Session)]) == 2


def test_each_session_is_a_source_versioned_by_its_last_update(home):
    db = fake.create(home)
    fake.add_session(db, fake.ROOT, updated=fake.T0)
    fake.add_session(db, fake.CHILD, parent=fake.ROOT, updated=fake.T0 + 5)
    assistant(db, fake.CHILD, "msg_k", 1)
    db.commit()
    db.close()
    path = str(fake.path_in(home))
    assert usage.sources(path) == {fake.ROOT: fake.T0, fake.CHILD: fake.T0 + 5}
    child = usage.read_source(path, fake.CHILD)
    assert {r.session for r in child} == {f"{fake.ROOT}/{fake.CHILD}"}
    assert [r.id for r in child if isinstance(r, records.Call)] == ["msg_k"]


def test_a_session_gone_is_none_so_its_usage_is_kept(home):
    fake.create(home).close()
    assert usage.read_source(str(fake.path_in(home)), "ses_gone") is None
