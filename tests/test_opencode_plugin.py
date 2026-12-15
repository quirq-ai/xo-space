import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from services.cowork_agent.adapters.opencode.runtime import config
from services.cowork_agent.adapters.opencode.runtime.gate import OpencodeGate

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

PLUGIN = Path(__file__).parents[1] / "services/cowork_agent/adapters/opencode/runtime/plugin/index.js"
HARNESS = Path(__file__).parent / "fakes/opencode/plugin_harness.mjs"
EVALUATE = {"sessionID": "s1", "agent": "build", "action": "shell", "resources": ["ls"], "effect": "ask",
            "source": {"id": "c1"}}
UNAVAILABLE = {"effect": "deny", "message": "XO policy unavailable"}


@pytest.fixture(autouse=True)
def state_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xp-", dir="/tmp") as root:
        monkeypatch.setenv("QUIRQ_STATE_ROOT", root)
        yield


class Harness:
    def __init__(self, process):
        self.process = process

    @classmethod
    async def start(cls, socket, review="1", **extra):
        env = {**os.environ, "XO_OPENCODE_SOCKET": str(socket), "XO_OPENCODE_REVIEW": review, **extra}
        process = await asyncio.create_subprocess_exec(
            "node", str(HARNESS), str(PLUGIN), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        harness = cls(process)
        harness.ready = await harness.next()
        return harness

    async def next(self):
        return json.loads(await asyncio.wait_for(self.process.stdout.readline(), 10))

    async def call(self, cmd, arg=None):
        self.process.stdin.write(json.dumps({"cmd": cmd, "arg": arg}).encode() + b"\n")
        return (await self.next())["result"]

    async def stop(self):
        self.process.kill()
        await self.process.wait()


async def deny_with_xo_message(message, gate):
    if message["op"] == "evaluate":
        return {"effect": "deny", "message": "XO denied: policy"}


def run(scenario_fn, *, required=(), socket_down=False, review="1", handler=deny_with_xo_message):
    async def main():
        gate = OpencodeGate(required)
        harness = None
        try:
            seen = []

            async def recording(message):
                seen.append(message)
                return await handler(message, gate)

            if not socket_down:
                await gate.listen(recording)
            harness = await Harness.start(gate.socket, review)
            if not socket_down:
                assert await gate.activated()
            await scenario_fn(gate, harness, seen)
        finally:
            if harness:
                await harness.stop()
            await gate.close()
    asyncio.run(asyncio.wait_for(main(), timeout=30))


def test_hello_is_sent_and_mcp_status_follows():
    async def scenario_fn(gate, harness, seen):
        assert gate.alive
        await asyncio.wait_for(gate.mcp_until(bool), 5)
        assert gate.mcp == {"xo_comms": {"status": "connected"}}
    run(scenario_fn, required=("xo_comms",))


def test_evaluate_round_trip_applies_xos_answer():
    async def scenario_fn(gate, harness, seen):
        await harness.call("before", {"id": "c1", "tool": "shell", "input": {"command": "ls"}})
        ev = await harness.call("evaluate", dict(EVALUATE))
        assert (ev["effect"], ev["message"]) == ("deny", "XO denied: policy")
        sent = seen[0]
        assert (sent["op"], sent["session"], sent["call"], sent["action"]) == ("evaluate", "s1", "c1", "shell")
        assert (sent["tool"], sent["input"]) == ("shell", {"command": "ls"})
    run(scenario_fn)


def test_two_evaluates_for_one_call_both_carry_the_input():
    async def scenario_fn(gate, harness, seen):
        await harness.call("before", {"id": "c1", "tool": "read", "input": {"path": "/etc/hosts"}})
        await harness.call("evaluate", {**EVALUATE, "action": "external_directory"})
        await harness.call("evaluate", {**EVALUATE, "action": "read"})
        evaluates = [m for m in seen if m["op"] == "evaluate"]
        assert [m["action"] for m in evaluates] == ["external_directory", "read"]
        assert [m["input"] for m in evaluates] == [{"path": "/etc/hosts"}] * 2
    run(scenario_fn)


def test_socket_down_denies_never_allows(tmp_path):
    async def scenario_fn(gate, harness, seen):
        ev = await harness.call("evaluate", dict(EVALUATE))
        assert {"effect": ev["effect"], "message": ev["message"]} == UNAVAILABLE
    run(scenario_fn, socket_down=True)


def test_lost_connection_denies_pending_and_later_evaluates():
    async def scenario_fn(gate, harness, seen):
        await gate.close()
        ev = await harness.call("evaluate", dict(EVALUATE))
        assert {"effect": ev["effect"], "message": ev["message"]} == UNAVAILABLE
    run(scenario_fn)


def test_review_off_leaves_evaluate_untouched():
    async def scenario_fn(gate, harness, seen):
        assert "evaluate" not in harness.ready["hooked"]
        assert await harness.call("before", {"id": "c1", "tool": "automation_create"}) == "ok"
        assert seen == []
    run(scenario_fn, review="0")


def test_the_tools_xo_blocks_are_its_own_list():
    async def scenario_fn(gate, harness, seen):
        for name in config.CODE_MODE_BUILTINS:
            tool = name.replace("*", "create")
            assert await harness.call("before", {"id": tool, "tool": tool}) == f"XO blocked {tool}"
        assert await harness.call("before", {"id": "c3", "tool": "shell", "input": {}}) == "ok"
    run(scenario_fn)


def test_with_no_welcome_every_tool_is_blocked_in_review():
    async def scenario_fn(gate, harness, seen):
        assert await harness.call("before", {"id": "c1", "tool": "shell", "input": {}}) == "XO blocked shell"
    run(scenario_fn, socket_down=True)


def test_a_gate_that_never_welcomes_cant_hold_the_start():
    async def main():
        with tempfile.TemporaryDirectory(prefix="xs-", dir="/tmp") as folder:
            async def silent(reader, writer):
                await reader.read()          # reads the hello, answers nothing
            server = await asyncio.start_unix_server(silent, path=f"{folder}/gate.sock")
            harness = await Harness.start(f"{folder}/gate.sock", XO_HARNESS_FAST_TIMERS="1")
            try:
                assert harness.ready["ready"] is True
                assert await harness.call("before", {"id": "c1", "tool": "shell", "input": {}}) == "XO blocked shell"
            finally:
                await harness.stop()
                server.close()
    asyncio.run(asyncio.wait_for(main(), timeout=30))


def test_only_the_events_xo_lists_are_forwarded():
    async def scenario_fn(gate, harness, seen):
        asked = {"sessionID": "s1", "id": "per_1", "metadata": {"required": True}, "source": {"id": "c9"}}
        await harness.call("event", {"type": "session.text.delta", "data": {"delta": "x"}})
        await harness.call("event", {"type": "permission.asked", "data": asked})
        await harness.call("event", {"type": "session.usage.updated", "data": {"tokens": 3}})
        await harness.call("event", {"type": "session.text.ended", "data": {"sessionID": "s1", "text": "x🐈"}})
        while len(seen) < 2:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert seen == [{"op": "event", "type": "permission.asked", "properties": asked},
                        {"op": "event", "type": "session.text.ended", "properties": {"sessionID": "s1", "length": 2}}]
    run(scenario_fn)


def test_stream_end_sends_gate_unloaded():
    async def scenario_fn(gate, harness, seen):
        await harness.call("end")
        while not seen:
            await asyncio.sleep(0.01)
        assert seen == [{"op": "gate_lost"}] and not gate.alive
    run(scenario_fn)


def test_interrupt_stops_the_child_session():
    async def scenario_fn(gate, harness, seen):
        await gate.send({"op": "interrupt", "session": "child-1"})
        assert await harness.next() == {"interrupted": {"sessionID": "child-1"}}
    run(scenario_fn)


def test_a_rejected_interrupt_is_contained():
    async def scenario_fn(gate, harness, seen):
        await gate.send({"op": "interrupt", "session": "bad"})
        assert await harness.next() == {"interrupted": {"sessionID": "bad"}}
        ev = await harness.call("evaluate", dict(EVALUATE))
        assert ev["effect"] == "deny" and ev["message"] == "XO denied: policy"
    run(scenario_fn)


def test_an_answer_without_a_valid_effect_is_unavailable():
    async def bogus(message, gate):
        if message["op"] == "evaluate":
            await gate.send({"op": "answer", "id": 1, "effect": "bogus"})
            await asyncio.sleep(0.2)

    async def scenario_fn(gate, harness, seen):
        ev = await harness.call("evaluate", dict(EVALUATE))
        assert {"effect": ev["effect"], "message": ev["message"]} == UNAVAILABLE
    run(scenario_fn, handler=bogus)


@pytest.mark.parametrize("required, calls", [((), 0), (("xo_comms",), 1)])
def test_no_more_listings_after_setup(required, calls):
    async def scenario_fn(gate, harness, seen):
        if required:
            await asyncio.wait_for(gate.mcp_until(bool), 5)
        await harness.call("event", {"type": "mcp.status.changed", "data": {"server": "xo_comms"}})
        assert await harness.call("listings") == calls
    run(scenario_fn, required=required)


def test_package_json_names_the_entry():
    package = json.loads(PLUGIN.with_name("package.json").read_text())
    assert package["type"] == "module" and package["main"] == "index.js"
