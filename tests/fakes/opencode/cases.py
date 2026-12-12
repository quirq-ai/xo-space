"""`opencode acp` as the conformance suite drives it: the plugin's hello to the gate, ACP's handshake, then a case."""

from __future__ import annotations

from typing import Any

from tests.fakes import answer, scenario
from tests.fakes.agy import acp as base
from tests.fakes.opencode import acp

CLIENT_CAPABILITIES = {"elicitation": {"form": {}}, "_meta": {"opencode/child-session-updates": True}}


def options(models=(("fake/m1", "Fake One"), ("fake/m2", "Fake Two")), current="fake/m1", efforts=()) -> list[dict[str, Any]]:
    found = [{"id": "model", "type": "select", "currentValue": current,
              "options": [{"value": value, "name": name} for value, name in models]}]
    if efforts:
        found.append({"id": "effort", "type": "select", "currentValue": efforts[0],
                      "options": [{"value": value, "name": value} for value in efforts]})
    return found


def handshake(*, hello: bool = True, servers: list[dict[str, Any]] | None = None, configured: list[dict[str, Any]] | None = None, **params: Any) -> list[dict[str, Any]]:
    steps = base.call("initialize", {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                     "authMethods": [{"id": "opencode-login"}]}, clientCapabilities=CLIENT_CAPABILITIES)
    if hello:
        steps += [{"gate_hello": {}}, {"gate": {"send": {"op": "mcp", "servers": servers or []}}}]
    return [*steps, *base.call("session/new", {"sessionId": base.SID, "configOptions": configured or options()},
                               mcpServers=[], **params)]


def probes(version: str = acp.VERSION) -> list[dict[str, Any]]:
    return [answer(["--version"], version)]


def per_model(listed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    steps = []
    for model in listed[0]["options"]:
        selected = [{**listed[0], "currentValue": model["value"]}, *listed[1:]]
        steps += base.call("session/set_config_option", {"configOptions": selected}, configId="model", value=model["value"])
    return steps


def catalog() -> dict[str, Any]:
    return scenario([*base.call("initialize", {"protocolVersion": 1, "authMethods": []}),
                     *base.call("session/new", {"sessionId": base.SID, "configOptions": options()}, mcpServers=[]),
                     *per_model(options()),
                     *base.call("session/delete", {}, sessionId=base.SID)], argv=probes())


def cases() -> dict[str, Any]:
    def on(steps: list[dict[str, Any]]) -> dict[str, Any]:
        return scenario([*handshake(), *steps], argv=probes())

    return {
        "turn": lambda: on([base.prompt(), base.tool_call("c1", "shell", {"command": "ls"}, kind="execute"),
                            base.tool_done("c1", "shell", {"command": "ls"}, output="README.md", kind="execute"),
                            *base.say("done"), base.done()]),
        "coordinator_write": lambda: on([
            base.prompt(), base.tool_call("w1", "write", {"filePath": "/work/x.txt", "content": "hi"}, kind="edit"),
            *base.ask("w1", "write", {"filePath": "/work/x.txt", "content": "hi"}, chosen="deny"),
            base.tool_done("w1", "write", {}, status="failed", output="denied", kind="edit"),
            *base.say("ok"), base.done()]),
        "held_permission": lambda: on([
            base.prompt(), base.tool_call("h1", "shell", {"command": "git push"}, kind="execute"),
            *base.ask("h1", "shell", {"command": "git push"}),
            base.tool_done("h1", "shell", {"command": "git push"}, output="pushed", kind="execute"),
            *base.say("pushed"), base.done()]),
        "interrupt": lambda: on([
            base.prompt(), base.tool_call("i1", "shell", {"command": "sleep 60"}, kind="execute"),
            {"expect": {"method": "session/cancel"}},
            base.tool_done("i1", "shell", {"command": "sleep 60"}, status="failed", output="cancelled", kind="execute"),
            base.done("cancelled"), base.prompt(), *base.say("still here"), base.done()]),
        "close": lambda: on([]),
        "unknown_wire": lambda: on([base.prompt(), base.update("brand_new_update", x=1), {"emit_raw": "not json at all"},
                                    *base.say("fine"), base.done()]),
    }
