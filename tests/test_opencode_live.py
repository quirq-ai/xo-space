"""OpenCode's real binary, opt-in: XO_TEST_OPENCODE=1 and OPENCODE_CLI_PATH; the Ollama tests also need XO_TEST_OLLAMA_URL."""

import asyncio
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.opencode import history, local_models, model_servers
from services.cowork_agent.adapters.opencode import runtime as runtime_module
from services.cowork_agent.adapters.opencode.runtime import runtime
from tests.fakes.host import ScriptedHost
from utils.commands import run, spawn_stream

FAKELLM = Path(__file__).parent / "fakes" / "opencode" / "fakellm.py"
OLLAMA_URL = os.environ.get("XO_TEST_OLLAMA_URL")
DUMMY_KEY = "dummy-key-not-a-secret"
ALLOW = c.PermissionDecision(allow=True)
DENY = c.PermissionDecision(allow=False, message="not in this project")

pytestmark = pytest.mark.skipif(not (os.environ.get("XO_TEST_OPENCODE") == "1" and os.environ.get("OPENCODE_CLI_PATH")),
                                reason="opt-in: set XO_TEST_OPENCODE=1 and OPENCODE_CLI_PATH")
needs_ollama = pytest.mark.skipif(not OLLAMA_URL, reason="opt-in: set XO_TEST_OLLAMA_URL")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="xo-live-", dir="/tmp") as root:
        for name in ("OPENCODE_DB", "OPENCODE_DISABLE_FREE_MODELS", "OPENROUTER_API_KEY", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG",
                     "OPENCODE_CONFIG_CONTENT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QUIRQ_STATE_ROOT", f"{root}/state")
        monkeypatch.setenv("HOME", f"{root}/home")
        for name, folder in (("CONFIG", "config"), ("DATA", "data"), ("STATE", "state-home"), ("CACHE", "cache")):
            monkeypatch.setenv(f"XDG_{name}_HOME", f"{root}/xdg/{folder}")
        (Path(root) / "work").mkdir()
        (Path(root) / "home").mkdir()
        yield Path(root)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Lab:
    def __init__(self, root: Path):
        self.root, self.work = root, root / "work"
        self.port, self.log = free_port(), root / "requests.jsonl"
        self.model_server = None
        self.session = None
        self.events: list[c.Event] = []
        self.host = None
        self._pump = None

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    async def start_model(self):
        self.model_server = await spawn_stream([sys.executable, str(FAKELLM), str(self.port), str(self.log)],
                                               cwd=str(self.root), env={"PATH": os.environ["PATH"]}, label="fakellm")
        for _ in range(100):
            if (await model_servers.listing(self.base_url, None, "fake", 1))[0] is None:
                return
            await asyncio.sleep(0.1)
        raise AssertionError("fakellm did not start")

    async def save_server(self):
        return await model_servers.save("fake", self.base_url, DUMMY_KEY, ["m1"])

    async def open(self, mode, *, decide=None, model="xo-fake/m1", **fields):
        self.host = ScriptedHost(decide=decide or (lambda req: ALLOW))
        spec = c.SessionSpec(cwd=str(self.work), model=model, permissions=c.PermissionPolicy(mode=mode), **fields)
        self.session = await runtime().open(spec, self.host, session_id="cse_live")
        self._pump = asyncio.ensure_future(self._collect())
        return self.session

    async def _collect(self):
        async for event in self.session.events():
            self.events.append(event)

    async def say(self, text, *, until=c.TurnFinished, timeout=90):
        seen = len(self.events)
        await self.session.send(c.UserInput(text=text))
        return await self.wait(until, since=seen, timeout=timeout)

    async def wait(self, kind, *, since=0, timeout=90, where=lambda event: True):
        async with asyncio.timeout(timeout):
            while True:
                found = next((e for e in self.events[since:] if isinstance(e, kind) and where(e)), None)
                if found:
                    return found
                await asyncio.sleep(0.05)

    def seen(self, kind):
        return [e for e in self.events if isinstance(e, kind)]

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    async def close(self):
        if self.session:
            await self.session.close()
        if self._pump:
            await asyncio.gather(self._pump, return_exceptions=True)
        if self.model_server:
            await self.model_server.terminate(2)


def live(body):
    async def main(root):
        lab = Lab(root)
        try:
            await lab.start_model()
            await lab.save_server()
            return await body(lab)
        finally:
            await lab.close()

    def test(isolated):
        asyncio.run(main(isolated))
    test.__name__ = body.__name__
    return test


def call(tool, args):
    return f"CALL {tool} {json.dumps(args)}"


@live
async def test_saved_server_is_accepted_as_a_v2_provider(lab):
    mine = next(m for m in await runtime().models() if m.id == "xo-fake/m1")
    assert mine.source == "OpenAI-compatible server"
    await lab.open("auto")
    done = await lab.say("TEXT hello from the fake")
    assert done.status == "completed" and "hello from the fake" in (done.text or "")
    sent = lab.requests()[-1]
    assert sent["body"]["model"] == "m1" and sent["headers"]["Authorization"] == f"Bearer {DUMMY_KEY}"


@live
async def test_auto_runs_without_xo(lab):
    await lab.open("auto")
    done = await lab.say(call("shell", {"command": "echo hi > made.txt"}) + "\nTEXT all done")
    assert done.status == "completed", done
    assert (lab.work / "made.txt").read_text().strip() == "hi"
    assert lab.host.permission_requests == []


@live
async def test_deny_keeps_the_turn(lab):
    await lab.open("ask", decide=lambda req: DENY)
    done = await lab.say(call("shell", {"command": "echo nope > no.txt"}) + "\nTEXT carried on")
    assert done.status == "completed", done
    assert not (lab.work / "no.txt").exists()
    assert "not in this project" in json.dumps(lab.requests()[-1]["body"]["messages"][-1])
    again = await lab.say("TEXT next turn")
    assert again.status == "completed"


@live
async def test_parallel_calls_held_together(lab):
    release, asked = asyncio.Event(), []

    async def hold(req):
        asked.append(req)
        await release.wait()
        return ALLOW
    await lab.open("ask", decide=hold)
    await lab.session.send(c.UserInput(text="CALLS " + json.dumps([["shell", {"command": "echo 1 > p1.txt"}],
                                                                   ["shell", {"command": "echo 2 > p2.txt"}]]) + "\nTEXT both"))
    async with asyncio.timeout(60):
        while len(asked) < 2:
            await asyncio.sleep(0.05)
    assert not (lab.work / "p1.txt").exists() and not (lab.work / "p2.txt").exists()
    release.set()
    done = await lab.wait(c.TurnFinished)
    assert done.status == "completed" and (lab.work / "p1.txt").exists() and (lab.work / "p2.txt").exists()


@live
async def test_interrupt_while_held(lab):
    held = asyncio.Event()

    async def hold(req):
        held.set()
        await asyncio.Event().wait()
    await lab.open("ask", decide=hold)
    await lab.session.send(c.UserInput(text=call("shell", {"command": "echo late > late.txt"}) + "\nTEXT never"))
    await asyncio.wait_for(held.wait(), 60)
    await lab.session.interrupt()
    done = await lab.wait(c.TurnFinished)
    assert done.status == "interrupted", done
    await asyncio.sleep(1)
    assert not (lab.work / "late.txt").exists()
    lab.host.decide = lambda req: ALLOW
    assert (await lab.say("TEXT next turn")).status == "completed"


@live
async def test_plugin_that_fails_to_load_refuses_the_session(lab):
    broken = lab.root / "broken-plugin"
    shutil.copytree(runtime_module.PLUGIN, broken)
    (broken / "index.js").write_text('export default { id: "xo", async setup() { throw new Error("boom"); } };\n')
    with mock.patch.object(runtime_module, "PLUGIN", broken), pytest.raises(c.RuntimeFailure) as refused:
        await lab.open("ask")
    version = (await run([os.environ["OPENCODE_CLI_PATH"], "--version"], timeout=20)).output.strip().splitlines()[0]
    assert refused.value.code == "spec_refused" and f"{version} didn't load XO's plugin" in refused.value.message


@live
async def test_a_replace_prompt_opens_a_session(lab):
    await lab.open("auto", system_prompt=c.SystemPrompt(text="You are a terse test agent.", mode="replace"))
    done = await lab.say("TEXT replaced ok")
    assert done.status == "completed" and "replaced ok" in (done.text or "")
    assert "terse test agent" in json.dumps(lab.requests()[-1]["body"]["messages"][0])


@live
async def test_background_subagent_review_after_turn_end(lab):
    asked = []

    def decide(req):
        asked.append(req)
        return ALLOW
    await lab.open("ask", decide=decide)
    child = call("shell", {"command": "sleep 3; echo child > child.txt"}) + "\nTEXT child finished"
    done = await lab.say(call("subagent", {"agent": "general", "description": "child task", "prompt": child})
                         + "\nTEXT parent waiting")
    assert done.status == "completed"
    finished = await lab.wait(c.RunFinished, timeout=60)
    assert finished.status == "completed"
    assert [r.command for r in asked if r.run] == ["sleep 3; echo child > child.txt"], asked
    assert (lab.work / "child.txt").exists()
    await lab.wait(c.SessionIdle, since=lab.events.index(done))


def local(base_url):
    return model_servers.save("ollama-live", base_url, None, None)


@needs_ollama
def test_ollama_end_to_end(isolated):
    async def main():
        saved = await local(OLLAMA_URL)
        lab = Lab(isolated)
        model = f"{saved['provider_id']}/{saved['models'][0]['id']}"
        try:
            await lab.open("auto", model=model)
            done = await lab.say("Reply with the single word ready.", timeout=300)
            assert done.status == "completed" and done.text
        finally:
            await lab.close()
    asyncio.run(main())


@needs_ollama
def test_ollama_window_matches(isolated):
    async def main():
        saved = await local(OLLAMA_URL)
        async with model_servers._client(5) as client:
            running = await model_servers._running_windows(client, model_servers._root(saved["base_url"]), None)
        for model in saved["models"]:
            assert model["window"] == running[model["id"]] >= model_servers.MIN_WINDOW
    asyncio.run(main())


@needs_ollama
def test_one_entry_with_ollama_running(isolated):
    async def main():
        saved = await local(OLLAMA_URL)
        listed = [m.id for m in await runtime().models()]
        mine = [m for m in listed if local_models.provider_id(m) == saved["provider_id"]]
        assert mine and not [m for m in listed if local_models.provider_id(m) == "ollama"]
    asyncio.run(main())


@live
async def test_server_killed_mid_turn_fails_naming_the_fix(lab):
    await lab.open("auto")
    seen = len(lab.events)
    await lab.session.send(c.UserInput(text="SLOWTEXT 20\nTEXT one two three four five six seven eight nine ten"))
    await lab.wait(c.TextDelta, since=seen)
    await lab.model_server.terminate(1)
    done = await lab.wait(c.TurnFinished, since=seen, timeout=180)     # OpenCode retries about 80 s before it gives up
    assert done.status == "failed" and "XO can't reach" in done.error and "Start it" in done.error, done
    await lab.start_model()
    assert (await lab.say("TEXT back again")).status == "completed"


@live
async def test_opencode_killed_mid_turn_is_a_crash_its_message_can_retry(lab):
    # the CLI itself dies (SIGKILL, not a close XO asked for): its turn says process_died first, as claude's does
    await lab.open("auto")
    seen = len(lab.events)
    await lab.session.send(c.UserInput(text="SLOWTEXT 20\nTEXT one two three four five six seven eight nine ten"))
    await lab.wait(c.TextDelta, since=seen)
    os.killpg(lab.session._rpc.process.pid, signal.SIGKILL)
    await lab.wait(c.SessionClosed, since=seen, timeout=30)
    ends = [e for e in lab.events[seen:] if isinstance(e, (c.Error, c.TurnFinished, c.SessionClosed))]
    assert [type(e).__name__ for e in ends] == ["Error", "TurnFinished", "SessionClosed"], ends
    assert (ends[0].code, ends[0].fatal, ends[0].retryable) == ("process_died", True, True), ends[0]
    assert ends[1].status == "failed" and ends[0].turn_id == ends[1].turn_id


@live
async def test_closing_mid_turn_is_not_a_crash(lab):
    await lab.open("auto")
    seen = len(lab.events)
    await lab.session.send(c.UserInput(text="SLOWTEXT 20\nTEXT one two three four five six seven eight nine ten"))
    await lab.wait(c.TextDelta, since=seen)
    await lab.session.close()
    await lab.wait(c.SessionClosed, since=seen, timeout=30)
    assert [e for e in lab.events[seen:] if isinstance(e, c.Error)] == []


@live
async def test_tool_part_is_one_row_updated_in_place(lab):
    await lab.open("auto")
    seen = len(lab.events)
    await lab.session.send(c.UserInput(text=call("shell", {"command": "sleep 1; echo x # " + "pad" * 40}) + "\nSLOWTEXT 3\nTEXT fin"))
    states = []
    async with asyncio.timeout(120):
        while not lab.seen(c.TurnFinished):
            with history.connect() as db:
                rows = db.execute("SELECT rowid, data FROM session_part WHERE type = 'tool'").fetchall() if db else []
            state = [(rowid, json.loads(data)["state"]["status"]) for rowid, data in rows]
            if state and state != (states[-1:] or [None])[0]:
                states.append(state)
            await asyncio.sleep(0.01)
    assert {len(state) for state in states} == {1} and len({state[0][0] for state in states}) == 1, states
    assert [state[0][1] for state in states][-1] == "completed" and len(states) >= 2, states


@live
async def test_the_oneshot_runs_no_tool_and_makes_no_call_of_its_own(lab):
    from services.cowork_agent.adapters.loader import try_load_capability
    secret, made = lab.root / "secret.txt", lab.root / "made.txt"
    secret.write_text("SECRET-4242")
    prompt = "\n".join((call("read", {"filePath": str(secret)}), call("shell", {"command": f"echo x > {made}"}),
                        "TEXT the summary"))

    class Launcher:
        async def spawn(self, argv, *, cwd, env, label):
            return await spawn_stream(argv, cwd=cwd, env=env, label=label)

    oneshot = try_load_capability("oneshot_prompt", agent="opencode").oneshot()
    done = await oneshot.complete(c.OneshotRequest(prompt=prompt, model="xo-fake/m1", timeout_s=120), Launcher())
    sent = [r["body"] for r in lab.requests() if r["path"].endswith("/chat/completions") and r["body"].get("stream")]
    assert [body.get("tools") or [] for body in sent] == [[]] * len(sent)        # no tool offered
    assert "the summary" in (done.text or "")
    assert "SECRET-4242" not in json.dumps(sent) and not made.exists()       # no tool ran
    assert len(sent) == 3 and all("CALL read" in json.dumps(body["messages"]) for body in sent)   # its two refused calls and the answer; no title call
    assert history.sessions(cwd=None, limit=50) == []                        # its session deleted
