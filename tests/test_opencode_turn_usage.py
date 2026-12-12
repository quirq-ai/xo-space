"""A turn cut by a restart keeps its tokens: OpenCode's database has every finished step's."""

from __future__ import annotations

import json
import sqlite3

from services.cowork_agent.adapters.contract import TokenUsage
from services.cowork_agent.adapters.loader import try_load_capability

NATIVE = "ses_d9fa9bbb4ffefbob4behEWBrC8"


def step(input, output, reasoning, read, done=True):
    return {"tokens": {"input": input, "output": output, "reasoning": reasoning, "cache": {"read": read, "write": 0}},
            "cost": 0, "time": {"created": 1, **({"completed": 2} if done else {})}}


def database(tmp_path, monkeypatch, messages):
    (tmp_path / "opencode").mkdir()
    db = sqlite3.connect(tmp_path / "opencode" / "opencode.db")
    db.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, data TEXT)")
    db.executemany("INSERT INTO session_message VALUES (?, ?, ?, ?, ?)",
                   [(f"msg_{seq}", session, kind, seq, json.dumps(data)) for seq, (session, kind, data) in enumerate(messages)])
    db.commit()
    db.close()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))


# as the raw log of turn ba7c2aae recorded them; XO stored output 562, reasoning 330 and cache 30336 for it
LINES = [
    '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":1}}',
    '{"jsonrpc":"2.0","id":2,"result":{"sessionId":"%s","configOptions":[]}}' % NATIVE,
    '{"xo.raw":"line","bytes":"x"}',
    '{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"%s","update":{"sessionUpdate":"agent_thought_chunk"' % NATIVE,
]


def test_a_cut_turns_tokens_are_its_finished_steps_since_its_prompt(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [
        (NATIVE, "user", {}), (NATIVE, "assistant", step(9, 9, 9, 9)), (NATIVE, "idle", {"outcome": "succeeded"}),
        (NATIVE, "user", {}), (NATIVE, "assistant", step(14498, 59, 135, 384)),
        (NATIVE, "assistant", step(264, 453, 195, 14848)), ("ses_other", "assistant", step(1, 1, 1, 1)),
        (NATIVE, "assistant", step(708, 50, 0, 15104)), (NATIVE, "assistant", step(5, 5, 5, 5, done=False))])
    module = try_load_capability("turn_usage", agent="opencode")
    assert module is not None, "a cut OpenCode turn loses its tokens"
    assert module.usage_of(LINES) == TokenUsage(input=15470, output=562, reasoning=330, cache_read=30336, cost_usd=0)


def test_a_turn_opencode_started_counts_from_the_previous_turns_end(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [(NATIVE, "user", {}), (NATIVE, "assistant", step(9, 9, 9, 9)),
                                     (NATIVE, "idle", {}), (NATIVE, "assistant", step(1, 2, 3, 4))])
    module = try_load_capability("turn_usage", agent="opencode")
    assert module.usage_of(LINES) == TokenUsage(input=1, output=2, reasoning=3, cache_read=4, cost_usd=0)


def test_no_session_or_no_finished_step_is_unknown(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [(NATIVE, "user", {}), (NATIVE, "assistant", step(1, 1, 1, 1, done=False))])
    module = try_load_capability("turn_usage", agent="opencode")
    assert module.usage_of(LINES) is None
    assert module.usage_of(LINES[:1]) is None


def test_a_malformed_step_counts_what_it_can(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [(NATIVE, "user", {}), (NATIVE, "assistant", {"tokens": {"input": 7, "cache": "x"},
                                                                                  "time": {"completed": 1}}),
                                     (NATIVE, "assistant", {"tokens": {"input": 1}, "time": "soon"})])
    module = try_load_capability("turn_usage", agent="opencode")
    assert module.usage_of(LINES) == TokenUsage(input=7)



def chunk(session, message, kind="agent_message_chunk"):
    return ('{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"%s","update":{"sessionUpdate":"%s",'
            '"messageId":"%s","content":{"type":"text","text":"x"}}}}' % (session, kind, message))


def cut(tokens):
    # SIGTERM: OpenCode ends the running step without tokens, then marks the turn interrupted
    return [(NATIVE, "assistant", tokens), (NATIVE, "assistant", {"finish": "error", "time": {"created": 3, "completed": 4}}),
            (NATIVE, "idle", {"outcome": "interrupted"})]


def test_a_turn_cut_by_sigterm_after_its_prompt_keeps_its_finished_steps(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [(NATIVE, "user", {}), (NATIVE, "assistant", step(9, 9, 9, 9)),
                                     (NATIVE, "idle", {"outcome": "succeeded"}), (NATIVE, "user", {}),
                                     *cut(step(14498, 59, 135, 384))])
    lines = [*LINES[:2], chunk(NATIVE, "msg_4:reasoning:0", "agent_thought_chunk"), chunk(NATIVE, "msg_5")]
    module = try_load_capability("turn_usage", agent="opencode")
    assert module.usage_of(lines) == TokenUsage(input=14498, output=59, reasoning=135, cache_read=384, cost_usd=0)


def test_a_cut_turn_opencode_started_counts_only_its_own_steps(tmp_path, monkeypatch):
    database(tmp_path, monkeypatch, [(NATIVE, "user", {}), (NATIVE, "assistant", step(9, 9, 9, 9)),
                                     (NATIVE, "idle", {"outcome": "succeeded"}), *cut(step(1, 2, 3, 4))])
    lines = [*LINES[:2], chunk("ses_child", "msg_1"), chunk(NATIVE, "msg_3")]
    module = try_load_capability("turn_usage", agent="opencode")
    assert module.usage_of(lines) == TokenUsage(input=1, output=2, reasoning=3, cache_read=4, cost_usd=0)
