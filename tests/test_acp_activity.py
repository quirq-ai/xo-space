import json
from pathlib import Path

import pytest

from services.cowork_agent.acp import history
from services.cowork_agent.acp.history import ActivitySource
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.visualizer.ingest import events
from services.cowork_agent.visualizer.ingest.jsonl_tail import OffsetStore

TS = "2026-12-10T10:00:00Z"


def item(id, type="text", **fields):
    return c.TranscriptItem(id=id, type=type, ts=TS, **fields)


@pytest.fixture
def indexed(monkeypatch):
    rows = [("work", "k", {"nativeSessionId": "s1"})]
    monkeypatch.setattr(history, "iter_sessionslist_rows", lambda backend: iter(rows))
    monkeypatch.setattr(history, "xo_projects_root", lambda: Path("/"))


class Rows(ActivitySource):
    name = "fake_db"

    def __init__(self, offsets):
        super().__init__(offsets)
        self.rows, self.asked, self.version, self.batch = [], [], 1, 100

    def stamp(self):
        return self.version

    def changes(self, cursors):
        for native, cursor in cursors.items():
            yield native, self.read(native, cursor)

    def read(self, native, cursor):
        self.asked.append(cursor)
        start = cursor[0] if cursor else 0
        end = min(start + self.batch, len(self.rows))
        return "/work", self.rows[start:end], [end], end < len(self.rows)


def test_a_cursor_reader_is_asked_only_when_its_stamp_moves(tmp_path, indexed):
    store = OffsetStore(tmp_path / "offsets.json")
    source = Rows(store)
    source.rows = [item("u1", "input"), item("t1", "tool_call", tool="write", kind="create_file", target="new.txt")]
    seen = list(source.poll_events())
    assert [type(e) for e in seen] == [events.SessionFirstSeen, events.MessageObserved, events.ToolUseObserved,
                                       events.FileTouched]
    assert seen[0].cwd == "/work" and seen[3].relative_path == "new.txt"
    assert list(source.poll_events()) == [] and source.asked == [None]
    source.rows.append(item("a1"))
    source.version += 1
    assert [type(e) for e in source.poll_events()] == [events.MessageObserved]
    assert source.asked == [None, [2]]
    assert json.loads((tmp_path / "offsets.json").read_text())["cursors"] == {"fake_db/s1": [3]}


def test_the_cursor_is_written_only_when_it_moved(tmp_path, indexed):
    source = Rows(OffsetStore(tmp_path / "offsets.json"))
    source.rows = [item("u1", "input")]
    list(source.poll_events())
    (tmp_path / "offsets.json").write_text("unchanged")
    source.version += 1
    assert list(source.poll_events()) == [] and source.asked == [None, [1]]
    assert (tmp_path / "offsets.json").read_text() == "unchanged"


def test_an_item_read_again_is_reported_once_and_the_memory_is_bounded(tmp_path, indexed, monkeypatch):
    monkeypatch.setattr(history, "EMITTED_PER_SESSION", 2)
    source = Rows(OffsetStore(tmp_path / "offsets.json"))
    source.read = lambda native, cursor: ("/work", [item("t1", "tool_call", tool="shell")], [1], False)
    assert [type(e) for e in source.poll_events()] == [events.SessionFirstSeen, events.ToolUseObserved]
    source.version += 1
    assert list(source.poll_events()) == []
    source.read = lambda native, cursor: ("/work", [item(f"t{n}", "tool_call", tool="shell") for n in (2, 3)], [3], False)
    source.version += 1
    assert len(list(source.poll_events())) == 2
    assert list(source._emitted["s1"]) == ["t2", "t3"]


def test_a_backlog_is_read_on_without_a_new_write_until_it_is_caught_up(tmp_path, indexed):
    source = Rows(OffsetStore(tmp_path / "offsets.json"))
    source.rows, source.batch = [item(f"a{n}") for n in range(5)], 2
    for _ in range(4):
        list(source.poll_events())
    assert source.asked == [None, [2], [4]]


def test_a_session_indexed_after_the_last_write_is_read(tmp_path, monkeypatch):
    rows = [("work", "k", {"nativeSessionId": "s1"})]
    monkeypatch.setattr(history, "iter_sessionslist_rows", lambda backend: iter(rows))
    monkeypatch.setattr(history, "xo_projects_root", lambda: Path("/"))
    source = Rows(OffsetStore(tmp_path / "offsets.json"))
    source.rows = [item("u1", "input")]
    list(source.poll_events())
    rows.append(("work", "k", {"nativeSessionId": "s2"}))
    assert [type(e) for e in source.poll_events()] == [events.SessionFirstSeen, events.MessageObserved]
    assert source.asked == [None, [1], None]


def test_a_busy_store_is_tried_again_next_tick(tmp_path, indexed):
    source = Rows(OffsetStore(tmp_path / "offsets.json"))
    source.rows = [item("u1", "input")]
    real = source.read
    def busy(native, cursor):
        raise c.RuntimeFailure("protocol", "locked", retryable=True)
    source.read = busy
    assert list(source.poll_events()) == []
    source.read = real
    assert [type(e) for e in source.poll_events()] == [events.SessionFirstSeen, events.MessageObserved]


class Lines(ActivitySource):
    name = "fake_lines"

    def __init__(self, offsets, path):
        super().__init__(offsets)
        self.path = path

    def files(self):
        yield "s1", "/work", self.path

    @staticmethod
    def decode(obj, base):
        return item(obj["id"], obj["type"])


def test_a_transcript_runtime_still_tails_its_files(tmp_path, indexed):
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text(json.dumps({"id": "u1", "type": "input"}) + "\n" + "not json\n")
    source = Lines(OffsetStore(tmp_path / "offsets.json"), transcript)
    assert [type(e) for e in source.poll_events()] == [events.SessionFirstSeen, events.MessageObserved]
    with transcript.open("a") as out:
        out.write(json.dumps({"id": "a1", "type": "text"}) + "\n")
    assert [e.role for e in source.poll_events()] == ["assistant"]
    assert list(source.poll_events()) == []
