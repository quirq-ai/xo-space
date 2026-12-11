import json

from tests.fakes import answer, expect, scenario
from tests.fakes.agy import acp


def catalog():
    return [answer(["--version"], "grok 1.0.92"), answer(["models"], "Available models:\n* grok-4.6")]


def models_probe():
    """Grok's model list as its ACP session/new gives it (the models probe)."""
    efforts = [{"id": e, "value": e, "label": e.title(), "default": e == "high"} for e in ("high", "medium", "low")]
    listed = {"currentModelId": "grok-4.6", "availableModels": [
        {"modelId": "grok-4.6", "name": "Grok 4.6",
         "_meta": {"supportsReasoningEffort": True, "reasoningEfforts": efforts}}]}
    return [*acp.call("initialize", {"protocolVersion": 1, "agentCapabilities": {}}),
            *acp.call("session/new", {"sessionId": acp.SID, "models": listed}),
            *acp.call("session/delete", {})]


def cases():
    def build(case):
        steps = acp.call("initialize", {"protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                                        "authMethods": [{"id": "grok.com"}]})
        steps += acp.call("session/new", {"sessionId": acp.SID})
        if case == "no_guard":
            return scenario(steps, argv=catalog())
        if case == "own_mode":       # Auto or Skip: no XO hook runs
            return scenario([*steps, acp.prompt(), *acp.say("done"), acp.done()], argv=catalog())
        steps.append({"plugin_hook": "SessionStart"})
        if case == "close":
            return scenario(steps, argv=catalog())
        steps.append(acp.prompt())
        if case == "unknown_wire":
            steps.append(acp.update("brand_new_update"))
        else:
            steps.append(acp.tool_call("c1", "Shell", {"command": "ls"}, kind="execute"))
        if case == "coordinator_write":
            steps.append({"plugin_hook": "PreToolUse",
                          "payload": {"tool_name": "Write", "tool_use_id": "c1",
                                      "tool_input": {"file_path": "/work/x.txt", "content": "hi"}}, "exit": 2})
        if case == "held_permission":
            steps.append({"emit": {"jsonrpc": "2.0", "id": 99, "method": "session/request_permission",
                                   "params": {"sessionId": acp.SID, "toolCall": {"toolCallId": "c1", "title": "Shell"},
                                              "options": [dict(kind=k, optionId=k) for k in ("allow_once", "reject_once")]}}})
            wanted = "allow_once" if case == "held_permission" else "reject_once"
            steps.append(expect({"id": 99, "result": {"outcome": {"optionId": wanted}}}))
        if case == "interrupt":
            steps.append(expect({"method": "session/cancel"}))
        if case != "unknown_wire":
            steps.append(acp.tool_done("c1", "Shell", {}, status="completed"))
        if case == "interrupt":
            steps += [acp.done("cancelled"), acp.prompt()]
        steps.extend([*acp.say("done"), acp.done()])
        return scenario(steps, argv=catalog())
    return {name: (lambda case=name: build(case)) for name in
            ("turn", "close", "coordinator_write", "held_permission", "interrupt", "unknown_wire", "no_guard", "own_mode")}


def transcript(home):
    root, child = "parent", "child"
    folder = home / ".grok/sessions/work"
    for key in (root, child):
        (folder / key).mkdir(parents=True)
        (folder / key / "summary.json").write_text(json.dumps({"info": {"id": key, "cwd": "/work"}}))
    child_meta = folder / root / "subagents" / child
    child_meta.mkdir(parents=True)
    (child_meta / "meta.json").write_text("{}")
    path = folder / child / "updates.jsonl"
    rows = [step["emit"] for step in (
        acp.update("user_message_chunk", content={"text": "question"}),
        acp.tool_call("c1", "Read", {}, kind="read"), acp.tool_done("c1", "Read", {}),
        *acp.say("answer"))]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return root, child
