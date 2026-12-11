"""OpenCode's oneshot (thread summaries): the run's argv and folders, its JSON events read, the session deleted."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.loader import try_load_capability

SID = "ses_d995d0ce4ffe9u7xCl0GBZmfis"


def event(kind, part, **extra):
    return json.dumps({"type": kind, "timestamp": 1, "sessionID": SID, "part": {"sessionID": SID, **part}, **extra})


# recorded from OpenCode 2.5.0 `run --format json` (texts shortened)
ANSWER = [
    event("step_start", {"messageID": "msg_1", "type": "step-start"}),
    event("text", {"messageID": "msg_1", "type": "text", "text": "```json\n{\"summary\": \"Fixed the login\"}\n```"}),
    event("step_finish", {"messageID": "msg_1", "type": "step-finish", "reason": "stop", "cost": 0.001,
                          "tokens": {"input": 648, "output": 22, "reasoning": 17, "cache": {"read": 4096, "write": 0}}}),
]
FREE_LIMIT = [json.dumps({"type": "error", "sessionID": SID, "error": {
    "type": "provider.free-limit", "message": "Free usage limit reached.", "status": 429}})]


class Handle:
    def __init__(self, lines, code=0):
        self._lines, self.code, self.stdin = lines, code, b""

    async def write(self, data):
        self.stdin += data

    async def close_stdin(self):
        pass

    async def lines(self):
        for line in self._lines:
            yield line.encode()

    async def wait(self):
        return self.code

    async def terminate(self, grace_s):
        pass


class Launcher:
    def __init__(self, lines, code=0):
        self.runs, self.answer = [], (lines, code)

    async def spawn(self, argv, *, cwd, env, label):
        config = Path(env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.jsonc"
        self.runs.append({"argv": argv, "cwd": cwd, "env": dict(env), "config": json.loads(config.read_text()),
                          "folder": sorted(os.listdir(cwd))})
        self.handles = getattr(self, "handles", []) + [Handle(*self.answer) if len(self.runs) == 1 else Handle([])]
        return self.handles[-1]


class OpencodeOneshotTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patched = mock.patch.dict(os.environ, {"HOME": home.name, "XDG_STATE_HOME": f"{home.name}/state",
                                               "QUIRQ_STATE_ROOT": f"{home.name}/quirq"})
        patched.start()
        self.addCleanup(patched.stop)
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            os.environ.pop(name, None)
        self.home = Path(home.name)
        self.module = try_load_capability("oneshot_prompt", agent="opencode")

    def complete(self, lines, *, code=0, **request):
        self.assertIsNotNone(self.module, "OpenCode has no oneshot_prompt capability")
        launcher = Launcher(lines, code)
        req = c.OneshotRequest(prompt="summarize", **request)
        return launcher, asyncio.run(self.module.oneshot().complete(req, launcher))

    def test_a_run_reads_none_of_the_persons_setup_and_denies_every_tool(self):
        launcher, _ = self.complete(ANSWER, model="opencode/hy4-flash-free")
        run = launcher.runs[0]
        self.assertEqual(run["argv"][1:], ["run", "--standalone", "--format", "json", "--title", "XO summary",
                                           "--archived", "--model", "opencode/hy4-flash-free"])
        env = run["env"]
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            self.assertFalse(env[name].startswith(str(self.home)), name)       # a temp folder, not the person's
        self.assertEqual((env["XDG_DATA_HOME"], env["XDG_CACHE_HOME"]),
                         (str(self.home / ".local" / "share"), str(self.home / ".cache")))    # logins and models
        self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        self.assertEqual(run["config"]["permissions"], [{"action": "*", "resource": "*", "effect": "deny"}])
        self.assertEqual((run["config"]["mcp"], run["folder"]), ({"servers": {}}, []))
        self.assertNotIn("plugins", run["config"])

    def test_the_answer_its_tokens_and_the_session_deleted(self):
        launcher, result = self.complete(ANSWER, output_schema={"type": "object"})
        self.assertEqual(result.structured, {"summary": "Fixed the login"})
        self.assertEqual((result.usage.input, result.usage.cache_read, result.usage.output, result.usage.reasoning),
                         (648, 4096, 22, 17))
        self.assertEqual(launcher.runs[1]["argv"][1:], ["session", "delete", "--standalone", SID])
        self.assertTrue(launcher.handles[0].stdin.decode().startswith("summarize\n\nReply with only a JSON object"))

    def test_the_persons_last_used_model_when_none_is_named(self):
        state = self.home / "state" / "opencode"
        state.mkdir(parents=True)
        (state / "model.json").write_text(json.dumps({"recent": [{"providerID": "openrouter", "modelID": "m1"}]}))
        launcher, _ = self.complete(ANSWER)
        self.assertEqual(launcher.runs[0]["argv"][-2:], ["--model", "openrouter/m1"])

    def test_a_free_limit_is_a_rate_limit(self):
        with self.assertRaises(c.RuntimeFailure) as raised:
            self.complete(FREE_LIMIT, code=1)
        self.assertEqual(raised.exception.code, "rate_limited")

    def test_a_failed_or_timed_out_run_still_deletes_its_session(self):
        store = self.home / ".local" / "share" / "opencode"
        store.mkdir(parents=True)

        class Recording(Launcher):
            async def spawn(self, argv, *, cwd, env, label):
                if argv[1] == "run":        # OpenCode stores the session before its first answer
                    with sqlite3.connect(store / "opencode.db") as db:
                        db.execute("CREATE TABLE IF NOT EXISTS session_v2 (id TEXT, parent_id TEXT, directory TEXT,"
                                   " title TEXT, time_updated INTEGER)")
                        db.execute("INSERT INTO session_v2 VALUES ('ses_made', NULL, ?, 'XO summary', 1)", (cwd,))
                return await super().spawn(argv, cwd=cwd, env=env, label=label)

        class Silent(Handle):
            async def lines(self):
                await asyncio.sleep(5)
                yield b""

        for lines, timeout in ((FREE_LIMIT, 60), ([], 0.05)):
            launcher = Recording(lines, 1)
            req = c.OneshotRequest(prompt="summarize", timeout_s=timeout)
            with mock.patch.object(Handle, "lines", Silent.lines) if timeout < 1 else contextlib.nullcontext():
                with self.assertRaises(c.RuntimeFailure):
                    asyncio.run(self.module.oneshot().complete(req, launcher))
            self.assertEqual([run["argv"][1:] for run in launcher.runs[1:]],
                             [["session", "delete", "--standalone", "ses_made"]], timeout)
            (store / "opencode.db").unlink()

    def test_core_never_picks_it_until_a_live_run_proved_it(self):
        self.assertEqual(self.module.oneshot().check().weakest("isolation").support, "emulated")
