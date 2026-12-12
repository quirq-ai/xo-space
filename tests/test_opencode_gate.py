import asyncio
import json
import os
import stat
import tempfile
from pathlib import Path

import pytest

from services.cowork_agent.adapters.contract import RuntimeFailure
from services.cowork_agent.adapters.opencode.runtime import config, session
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate
from tests.fakes import expect, install, scenario

LIMIT = 64 * 1024 * 1024
OPENCODE_MCP = [{"name": "deadsrv", "status": {"status": "failed", "error": "ECONNREFUSED"}},
                {"name": "xoprobe", "status": {"status": "connected"}}]
NORMALIZED_MCP = {"deadsrv": {"status": "failed", "error": "ECONNREFUSED"}, "xoprobe": {"status": "connected"}}
DENIED = {"effect": "deny", "message": "XO couldn't review this call"}


@pytest.fixture(autouse=True)
def state_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xg-", dir="/tmp") as root:
        monkeypatch.setenv("QUIRQ_STATE_ROOT", root)
        yield Path(root)


CLIENTS = []


def run(scenario_fn):
    async def main():
        gate = OpencodeGate()
        try:
            await scenario_fn(gate)
        finally:
            for client in CLIENTS:
                client.writer.close()
            CLIENTS.clear()
            await gate.close()
    asyncio.run(asyncio.wait_for(main(), timeout=20))


class Plugin:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, gate):
        reader, writer = await asyncio.open_unix_connection(str(gate.socket), limit=LIMIT)
        CLIENTS.append(cls(reader, writer))
        return CLIENTS[-1]

    def send(self, **message):
        self.writer.write(json.dumps(message).encode() + b"\n")

    async def read(self):
        return json.loads(await self.reader.readline())

    async def hello(self):
        self.send(op="hello")
        return await self.read()


def evaluate(id, **extra):
    return {"op": "evaluate", "id": id, "session": "s1", "call": f"c{id}", "action": "shell",
            "resources": ["ls"], "tool": "shell", "input": {}, "effect": "ask", **extra}


async def allow_all(message):
    return {"effect": "allow", "message": ""}


def test_hello_activates_and_the_welcome_carries_xos_lists():
    async def scenario_fn(gate):
        await gate.listen(allow_all)
        assert stat.S_IMODE(gate.folder.stat().st_mode) == 0o700
        assert not gate.alive
        plugin = await Plugin.connect(gate)
        assert await plugin.hello() == {"op": "welcome", "events": list(session.EVENTS),
                                               "blocked": list(config.CODE_MODE_BUILTINS), "required": []}
        assert await gate.activated() is True
        assert gate.alive and gate.mcp == {}
    run(scenario_fn)


def test_activated_times_out_without_a_plugin():
    async def scenario_fn(gate):
        await gate.listen(allow_all)
        assert await gate.activated(timeout=0.05) is False
    run(scenario_fn)


def test_evaluate_round_trip_with_message():
    seen = []

    async def handler(message):
        seen.append(message)
        return {"effect": "deny", "message": "XO denied: protected path"}

    async def scenario_fn(gate):
        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(**evaluate(7))
        assert await plugin.read() == {"op": "answer", "id": 7, "effect": "deny", "message": "XO denied: protected path"}
        assert seen[0]["op"] == "evaluate" and seen[0]["call"] == "c7"
    run(scenario_fn)


def test_parallel_evaluates_answer_out_of_order():
    async def scenario_fn(gate):
        slow = asyncio.Event()

        async def handler(message):
            if message["id"] == 1:
                await slow.wait()
            return {"effect": "allow", "message": f"answer {message['id']}"}

        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(**evaluate(1))
        plugin.send(**evaluate(2))
        assert (await plugin.read())["id"] == 2
        slow.set()
        assert (await plugin.read())["id"] == 1
    run(scenario_fn)


def test_a_6mb_evaluate_is_answered():
    async def handler(message):
        return {"effect": "allow", "message": str(len(message["input"]["content"]))}

    async def scenario_fn(gate):
        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(**evaluate(1, input={"content": "x" * 6_000_000}))
        assert (await plugin.read())["message"] == "6000000"
    run(scenario_fn)


def test_unload_and_lost_connection_report_gate_lost():
    async def scenario_fn(gate):
        lost = []

        async def handler(message):
            lost.append(message)

        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(op="gate_unloaded")
        await plugin.writer.drain()
        while not lost:
            await asyncio.sleep(0.01)
        plugin.writer.close()
        await asyncio.sleep(0.05)
        assert lost == [{"op": "gate_lost"}] and not gate.alive

    async def lost_connection(gate):
        lost = asyncio.Queue()

        async def handler(message):
            await lost.put(message)

        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.writer.close()
        assert await asyncio.wait_for(lost.get(), 5) == {"op": "gate_lost"}
        assert not gate.alive
    run(scenario_fn)
    run(lost_connection)


def test_handler_error_denies():
    async def handler(message):
        raise ValueError("boom")

    async def scenario_fn(gate):
        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(**evaluate(3))
        assert await plugin.read() == {"op": "answer", "id": 3, **DENIED}
        plugin.send(op="event", type="permission.asked", properties={})
        plugin.send(**evaluate(4))
        assert (await plugin.read())["id"] == 4
    run(scenario_fn)


@pytest.mark.parametrize("reply", [{}, {"effect": "maybe"}, {"message": "x"}, "allow", None])
def test_an_invalid_reply_denies(reply):
    async def handler(message):
        return reply

    async def scenario_fn(gate):
        await gate.listen(handler)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(**evaluate(5))
        assert await plugin.read() == {"op": "answer", "id": 5, **DENIED}
    run(scenario_fn)


def test_an_mcp_push_wakes_whoever_waits_on_it():
    async def scenario_fn(gate):
        await gate.listen(allow_all)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        waiting = asyncio.ensure_future(gate.mcp_until(lambda listed: "xoprobe" in listed))
        plugin.send(op="mcp", servers=[])
        await asyncio.sleep(0.05)
        assert not waiting.done()
        plugin.send(op="mcp", servers=OPENCODE_MCP)
        await asyncio.wait_for(waiting, 5)
        assert gate.mcp == NORMALIZED_MCP
    run(scenario_fn)


def test_a_server_without_a_status_object_keeps_the_gate():
    async def scenario_fn(gate):
        await gate.listen(allow_all)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        plugin.send(op="mcp", servers=[{"name": "odd", "status": None}, *OPENCODE_MCP])
        await asyncio.wait_for(gate.mcp_until(lambda listed: "xoprobe" in listed), 5)
        assert gate.alive and gate.mcp == {"odd": {}, **NORMALIZED_MCP}
    run(scenario_fn)


def test_socket_path_too_long(state_root, monkeypatch):
    long_root = state_root / ("d" * 90)
    monkeypatch.setenv("QUIRQ_STATE_ROOT", str(long_root))

    async def scenario_fn(gate):
        with pytest.raises(RuntimeFailure) as raised:
            await gate.listen(allow_all)
        assert raised.value.code == "spec_refused" and str(gate.socket) in raised.value.message
    run(scenario_fn)


def test_close_removes_the_folder():
    async def scenario_fn(gate):
        await gate.listen(allow_all)
        plugin = await Plugin.connect(gate)
        await plugin.hello()
        assert gate.folder.is_dir()
        await gate.close()
        assert not gate.folder.exists() and not gate.alive
    run(scenario_fn)


def test_fake_cli_gate_steps(tmp_path):
    answers = []

    async def handler(message):
        answers.append(message)
        return {"effect": "deny", "message": "no"}

    steps = [{"gate_hello": {}},
             {"gate": {"send": evaluate(1)}},
             {"gate": {"expect": {"op": "answer", "id": 1}, "bind": {"effect": "effect"}}},
             {"gate": {"send": {"op": "event", "type": "permission.asked", "properties": {"id": "$effect"}}}},
             {"gate_close": True}]
    fake = install("opencode", tmp_path / "bin", scenario(steps))

    async def scenario_fn(gate):
        await gate.listen(handler)
        child = await asyncio.create_subprocess_exec(
            str(fake.path), env={**os.environ, "XO_OPENCODE_SOCKET": str(gate.socket)})
        assert await child.wait() == 0
        while len(answers) < 3:
            await asyncio.sleep(0.01)
        assert [m["op"] for m in answers] == ["evaluate", "event", "gate_lost"]
        assert answers[1]["properties"] == {"id": "deny"}
    run(scenario_fn)
    assert fake.invocations()[0]["exit"] == 0 and "mismatch" not in fake.invocations()[0]
