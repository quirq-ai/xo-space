"""The fake-CLI engine: plays a scripted scenario over newline-delimited JSON.

Run as ``python -I engine.py --cli NAME --scenario FILE --record FILE -- ARGV...``
(``tests.fakes.install`` writes a shim that does this). Stdlib only: it runs
outside the project's venv imports, as the real CLI would.

A scenario is a JSON object:

``argv``
    A list of ``{"argv": [...], "stdout": "...", "stderr": "...", "exit": N}``.
    An invocation whose arguments equal one of them prints it and exits, as a
    model-free CLI call does (``--version``, ``auth status --json``).
``steps``
    Played in order for any other invocation; or ``by_prompt``, a list of
    ``{"contains": TEXT, "steps": [...]}``: the first whose text is in the
    system prompt the CLI was given (claude: ``--append-system-prompt-file``)
    is played, so one fake can be several sessions' agents; ``probe``,
    ``{"flag": ARG, "steps": [...]}``, is played by a process whose argv has
    ARG (a runtime's models probe):

    ``{"emit": OBJ}``            print OBJ as one JSON line
    ``{"emit_raw": "TEXT"}``     print TEXT as a line as it is (malformed data)
    ``{"expect": OBJ, "bind": {"NAME": "dotted.path"}}``
                                 read one stdin line; every key in OBJ must
                                 match (recursively); bind values for later;
                                 ``"bind_re": {"NAME": ["dotted.path", "regex"]}``
                                 binds the regex's first group in that value
    ``{"stderr": "TEXT"}``       write a stderr line
    ``{"mcp": {"server": NAME, "tool": TOOL, "arguments": {...}}, "bind": {"NAME": "dotted.path"}}``
                                 call an MCP tool the way the CLI would: the
                                 server's URL and headers come from the CLI's
                                 own MCP config (claude: ``--mcp-config``),
                                 with ``${VAR}`` expanded from the env; bind
                                 values of the tool's JSON result. The
                                 outcome is recorded as ``mcp``
    ``{"write": {"path": PATH, "text": TEXT}}``
                                 write a file the way the CLI's own edit tool
                                 would (PATH relative to the working folder,
                                 its folders made)
    ``{"sleep": SECONDS}``
    ``{"wait_for_file": PATH}``  go on once the test makes PATH: for a step that
                                 must follow something XO does, which a sleep
                                 can only guess at
    ``{"spawn": ARGV, "setsid": BOOL}``
                                 start ARGV and leave it running, as a tool's
                                 command does (``setsid``: in a session of its
                                 own, out of the CLI's process group); its pid
                                 is recorded as ``spawned``
    ``{"until": OBJ, "steps": [...], "pace": SECONDS, "bind": {...}, "then": [...]}``
                                 play STEPS as a model streams them: after
                                 each, wait up to PACE for a stdin line. One
                                 matching OBJ (as ``expect``; any other line
                                 is a mismatch) skips the steps left, binds,
                                 and plays THEN instead, as a CLI drops what
                                 its model was still streaming when the host
                                 interrupts it. Recorded as ``cut``: the index
                                 of the last step played (``after``), the
                                 milliseconds from its line to the interrupt
                                 (``ms``) and how many steps were ``skipped``
    ``{"exit": CODE}``
    ``{"on_signal": "SIGINT", "steps": [...], "exit": CODE}``
                                 from now on, that signal plays those steps
                                 and exits
    ``{"hook": {"event": EVENT, "payload": {...}}, "expect_decision": D, "bind": {...}}``
                                 agy only: run XO's plugin hook for EVENT the
                                 way agy does (its ``hooks.json`` under
                                 ``$HOME/.gemini/config/plugins/xo``, the
                                 payload on stdin); an answer whose
                                 ``decision`` isn't D fails; bind values of
                                 the answer (missing ones bind ""). The
                                 answer is recorded as ``hook``
    ``{"gate_hello": {}}``
                                 opencode only: connect to XO's gate
                                 (``$XO_OPENCODE_SOCKET``) the way its plugin
                                 does and say hello; XO must answer welcome
    ``{"gate": {"send": OBJ, "expect": OBJ, "bind": {...}}}``
                                 send OBJ to the gate as one line (bound
                                 ``"$NAME"`` values filled in), then read one
                                 line, which must match ``expect``; bind its
                                 values. Each line read is recorded as ``gate``
    ``{"gate_close": true}``     close the gate's connection

    Or ``runs``, a list of step lists: the n-th invocation that isn't a
    fixed ``argv`` answer plays the n-th (a CLI the runtime starts again on
    the same conversation, as agy after an interrupt). For agy, ``by_prompt``
    reads the prompt from XO's SessionStart hook (its role's system message).

    A string value ``"$NAME"`` anywhere in an emitted object is replaced by the
    bound value. When the steps run out the fake waits for stdin to close,
    then exits 0, like a CLI with nothing left to do.

The record file gets one JSON line per thing that happened: the invocation
(``argv``, ``cwd``, ``env``), each stdin line, each signal, the exit. A step
that doesn't match writes ``mismatch`` there and on stderr, and exits 97.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import time

MISMATCH_EXIT = 97
FILE_WAIT_S = 30.0


class Fake:
    def __init__(self, cli: str, scenario: dict, record_path: str, argv: list[str]) -> None:
        self.cli = cli
        self.scenario = scenario
        self.record_path = record_path
        self.argv = argv
        self.bound: dict[str, object] = {}
        if cli == "claude":
            self.bound["launch_mode"] = argv[argv.index("--permission-mode") + 1] \
                if "--permission-mode" in argv else "default"
        self.stdin = b""                 # read from stdin, not yet taken as a line
        self.gate: socket.socket | None = None
        self.gate_buffer = b""

    def waiting(self, timeout: float) -> bool:
        """Whether a stdin line (or its end) comes within ``timeout`` seconds."""
        return b"\n" in self.stdin or bool(select.select([0], [], [], timeout)[0])

    def record(self, **entry: object) -> None:
        # Every line names its process, so runs that overlap never interleave
        # in ``FakeCli.invocations()``. One append is not enough to keep two
        # processes' lines apart (a short write lets another line in between:
        # agy's background usage probe shares the fake), so each line is
        # written under an exclusive lock on the file.
        data = (json.dumps({"pid": os.getpid(), **entry}) + "\n").encode("utf-8")
        fd = os.open(self.record_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            while data:
                data = data[os.write(fd, data):]
        finally:
            os.close(fd)                # closing releases the lock

    def out(self, line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def substitute(self, value: object) -> object:
        if isinstance(value, str) and value.startswith("$") and value[1:] in self.bound:
            return self.bound[value[1:]]
        if isinstance(value, dict):
            return {k: self.substitute(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.substitute(v) for v in value]
        return value

    def finish(self, code: int) -> None:
        self.record(exit=code)
        sys.stdout.flush()
        os._exit(code)

    def fail(self, step: int, why: str) -> None:
        self.record(mismatch={"step": step, "why": why})
        sys.stderr.write(f"fake {self.cli}: step {step}: {why}\n")
        sys.stderr.flush()
        self.finish(MISMATCH_EXIT)

    def read_line(self) -> str | None:
        """The next stdin line, read from the descriptor itself (no hidden
        buffer), so ``waiting`` can tell when one has come."""
        while b"\n" not in self.stdin:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            self.stdin += chunk
        if not self.stdin:
            return None
        raw, _, self.stdin = self.stdin.partition(b"\n")
        line = raw.decode("utf-8", errors="replace")
        try:
            self.record(stdin=json.loads(line))
        except ValueError:
            self.record(stdin_raw=line)
        return line

    def run(self) -> None:
        self.record(argv=self.argv, cwd=os.getcwd(), env=dict(os.environ))
        for fixed in self.scenario.get("argv", []):
            if fixed["argv"] == self.argv:
                if fixed.get("stdout"):
                    self.out(fixed["stdout"])
                if fixed.get("stderr"):
                    sys.stderr.write(fixed["stderr"] + "\n")
                self.finish(int(fixed.get("exit", 0)))
        for index, step in enumerate(self.steps()):
            self.play(index, step)
        while self.read_line() is not None:
            pass
        self.finish(0)

    def steps(self) -> list:
        if "runs" in self.scenario:
            runs = self.scenario["runs"]
            index = self.earlier_runs()
            if index >= len(runs):
                self.fail(0, f"started a {index + 1}th time; the scenario has {len(runs)} runs")
            return runs[index]
        if "by_prompt" not in self.scenario:
            return self.scenario.get("steps", [])
        probe = self.scenario.get("probe")
        if probe is not None and probe["flag"] in self.argv:
            return probe["steps"]
        prompt = ""
        if self.cli == "agy":
            answer = self.run_hook("SessionStart", {})
            try:
                prompt = answer["injectSteps"][0]["systemMessage"]["systemMessage"]
            except (KeyError, IndexError, TypeError):
                prompt = ""
        if "--append-system-prompt-file" in self.argv:
            with open(self.argv[self.argv.index("--append-system-prompt-file") + 1], encoding="utf-8") as f:
                prompt = f.read()
        for entry in self.scenario["by_prompt"]:
            if entry["contains"] in prompt:
                return entry["steps"]
        self.fail(0, "no scenario for this system prompt")
        return []

    def play(self, index: int, step: dict) -> None:
        if "emit" in step:
            response = self.substitute(step["emit"])
            if step.get("echo_thread_permissions"):
                response["result"] = {**self.bound["thread_permissions"], **response["result"]}
            self.out(json.dumps(response))
        elif "emit_raw" in step:
            self.out(step["emit_raw"])
        elif "expect" in step:
            self.take(index, step["expect"], step)
        elif "plugin_hook" in step:
            folder = self.argv[self.argv.index("--plugin-dir") + 1]
            with open(os.path.join(folder, "hooks", "hooks.json"), encoding="utf8") as stream:
                hooks = json.load(stream)["hooks"]
            definition = hooks[step["plugin_hook"]][0]
            handler = definition.get("hooks", [definition])[0]
            result = subprocess.run(shlex.split(handler["command"]), input=json.dumps(step.get("payload", {})),
                                    text=True, capture_output=True, timeout=5)
            if result.returncode != step.get("exit", 0):
                self.fail(index, "unexpected plugin hook decision")
        elif "until" in step:
            for at, inner in enumerate(step["steps"]):
                self.play(index, inner)
                played = time.monotonic()
                if self.waiting(float(step.get("pace", 0))):
                    self.take(index, step["until"], step)
                    self.record(cut={"after": at, "ms": round((time.monotonic() - played) * 1000, 1),
                                     "skipped": len(step["steps"]) - at - 1})
                    for then in step.get("then", []):
                        self.play(index, then)
                    break
        elif "stderr" in step:
            sys.stderr.write(step["stderr"] + "\n")
            sys.stderr.flush()
        elif "mcp" in step:
            outcome = self.mcp_call(**self.substitute(step["mcp"]))
            self.record(mcp=outcome)
            for name, path in step.get("bind", {}).items():
                self.bound[name] = dig(outcome["result"], path)
        elif "hook" in step:
            hook = self.substitute(step["hook"])
            answer = self.run_hook(hook["event"], hook.get("payload") or {})
            self.record(hook={"event": hook["event"], "answer": answer})
            wanted = step.get("expect_decision")
            if wanted is not None and answer.get("decision") != wanted:
                self.fail(index, f"XO's hook answered {json.dumps(answer)[:300]}, not {wanted}")
            for name, path in step.get("bind", {}).items():
                try:
                    self.bound[name] = dig(answer, path)
                except (KeyError, IndexError, TypeError):
                    self.bound[name] = ""
        elif "gate_hello" in step:
            self.gate_hello(index, step["gate_hello"])
        elif "gate" in step:
            self.gate_exchange(index, self.substitute(step["gate"]), step["gate"].get("bind", {}))
        elif "gate_close" in step:
            self.gate.close()
        elif "write" in step:
            path = os.path.join(os.getcwd(), step["write"]["path"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(step["write"]["text"])
        elif "sleep" in step:
            time.sleep(float(step["sleep"]))
        elif "wait_for_file" in step:
            deadline = time.monotonic() + FILE_WAIT_S
            while not os.path.exists(step["wait_for_file"]):
                if time.monotonic() > deadline:
                    self.fail(index, f"no {step['wait_for_file']} after {FILE_WAIT_S:g} s")
                time.sleep(0.01)
        elif "spawn" in step:
            child = subprocess.Popen(step["spawn"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=bool(step.get("setsid")))
            self.record(spawned={"pid": child.pid, "argv": step["spawn"], "setsid": bool(step.get("setsid"))})
        elif "on_signal" in step:
            signum = getattr(signal, step["on_signal"])
            then, code = step.get("steps", []), int(step.get("exit", 0))

            def handler(_signum: int, _frame: object) -> None:
                self.record(signal=step["on_signal"])
                for inner in then:
                    self.play(index, inner)
                self.finish(code)

            signal.signal(signum, handler)
        elif "exit" in step:
            self.finish(int(step["exit"]))
        else:
            self.fail(index, f"unknown step {json.dumps(step)}")


    def gate_send(self, message: dict) -> None:
        self.gate.sendall(json.dumps(message).encode("utf-8") + b"\n")

    def gate_line(self, index: int) -> dict:
        while b"\n" not in self.gate_buffer:
            chunk = self.gate.recv(1 << 20)
            if not chunk:
                self.fail(index, "the gate closed")
            self.gate_buffer += chunk
        raw, _, self.gate_buffer = self.gate_buffer.partition(b"\n")
        message = json.loads(raw)
        self.record(gate=message)
        return message

    def gate_hello(self, index: int, hello: dict) -> None:
        self.gate = socket.socket(socket.AF_UNIX)
        self.gate.connect(os.environ["XO_OPENCODE_SOCKET"])
        self.gate_send({"op": "hello", **hello})
        if self.gate_line(index).get("op") != "welcome":
            self.fail(index, "the gate didn't answer welcome")

    def gate_exchange(self, index: int, step: dict, bind: dict) -> None:
        if "send" in step:
            self.gate_send(step["send"])
        if "expect" in step:
            got = self.gate_line(index)
            if not matches(step["expect"], got):
                self.fail(index, f"expected {json.dumps(step['expect'])} from the gate, got {json.dumps(got)[:400]}")
            for name, path in bind.items():
                self.bound[name] = dig(got, path)

    def take(self, index: int, expected: dict, step: dict) -> None:
        """Read one stdin line; it must match ``expected``. Binds the
        step's ``bind`` and ``bind_re`` values from it."""
        line = self.read_line()
        if line is None:
            self.fail(index, f"expected {json.dumps(expected)}, stdin closed")
        try:
            got = json.loads(line)
        except ValueError:
            self.fail(index, f"expected JSON, got {line[:200]!r}")
        if not matches(expected, got):
            self.fail(index, f"expected {json.dumps(expected)}, got {line[:400]}")
        if step.get("echo_thread_permissions"):
            params = got.get("params", {})
            permissions = {key: params[key] for key in ("approvalPolicy", "approvalsReviewer") if key in params}
            sandbox = {"danger-full-access": "dangerFullAccess", "workspace-write": "workspaceWrite"}.get(
                params.get("sandbox"))
            if sandbox is not None:
                permissions["sandbox"] = {"type": sandbox}
            self.bound["thread_permissions"] = permissions
        for name, path in step.get("bind", {}).items():
            self.bound[name] = dig(got, path)
        for name, (path, pattern) in step.get("bind_re", {}).items():
            found = re.search(pattern, str(dig(got, path)))
            if found is None:
                self.fail(index, f"no {pattern!r} in {str(dig(got, path))[:300]}")
            self.bound[name] = found.group(1)

    def earlier_runs(self) -> int:
        """How many invocations before this one played steps (not a fixed
        ``argv`` answer)."""
        fixed = [f["argv"] for f in self.scenario.get("argv", [])]
        count = 0
        try:
            with open(self.record_path, encoding="utf-8") as f:
                for line in f:
                    entry = json.loads(line)
                    if "argv" in entry and entry.get("pid") != os.getpid() and entry["argv"] not in fixed:
                        count += 1
        except FileNotFoundError:
            pass
        return count

    def plugin_file(self, name: str) -> str:
        return os.path.join(os.environ.get("HOME", ""), ".gemini", "config", "plugins", "xo", name)

    def run_hook(self, event: str, payload: dict) -> dict:
        """XO's hook for ``event``, run as agy runs it: its command with the
        event's JSON on stdin, in the plugin's folder; its stdout parsed."""
        import subprocess
        with open(self.plugin_file("hooks.json"), encoding="utf-8") as f:
            hooks = json.load(f)
        entries = [h for spec in hooks.values() for h in spec.get(event, [])]
        if event in ("PreToolUse", "PostToolUse"):
            entries = [h for group in entries for h in group.get("hooks", [])]
        if not entries:
            return {}
        done = subprocess.run(["sh", "-c", entries[0]["command"]], input=json.dumps(payload), text=True,
                              capture_output=True, cwd=os.path.dirname(self.plugin_file("hooks.json")),
                              timeout=entries[0].get("timeout", 30))
        try:
            answer = json.loads(done.stdout or "null")
        except ValueError:
            answer = None
        return answer if isinstance(answer, dict) else {"unparsed": done.stdout[:300]}

    def mcp_call_agy(self, *, server: str, tool: str, arguments: dict, conversation: str = "") -> dict:
        """One ``tools/call`` through XO's plugin relay for ``server``, run
        as agy runs a plugin's stdio MCP server."""
        import subprocess
        with open(self.plugin_file("mcp_config.json"), encoding="utf-8") as f:
            entry = json.load(f)["mcpServers"][server]
        proc = subprocess.Popen([entry["command"], *entry.get("args", [])], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)

        def ask(msg: dict) -> dict:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    return {"error": {"message": "the relay closed"}}
                got = json.loads(line)
                if got.get("id") == msg["id"]:
                    return got
        try:
            ask({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            listed = ask({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            listed = (listed.get("result") or {}).get("tools") or []
            meta = {"antigravity.google/conversation_id": conversation,
                    "antigravity.google/root_conversation_id": conversation}
            answer = ask({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments, "_meta": meta}})
        finally:
            proc.kill()
            proc.wait()
        if "error" in answer:
            return {"tool": tool, "status": 500, "error": str(answer["error"]), "result": None, "listed": listed}
        result = answer["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            return {"tool": tool, "status": 200, "error": text, "result": None, "listed": listed}
        return {"tool": tool, "status": 200, "result": json.loads(text), "listed": listed}

    def mcp_call(self, *, server: str, tool: str, arguments: dict, **extra: object) -> dict:
        """POST one ``tools/call`` to the server the CLI was given. The
        outcome: the HTTP status, and the tool's result (its JSON text
        parsed) or its error text. agy reaches its servers through XO's
        plugin relay instead (``mcp_call_agy``)."""
        if self.cli == "agy":
            return self.mcp_call_agy(server=server, tool=tool, arguments=arguments, **extra)
        config = json.load(open(self.argv[self.argv.index("--mcp-config") + 1], encoding="utf-8"))
        entry = config["mcpServers"][server]
        headers = {k: re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), v)
                   for k, v in entry.get("headers", {}).items()}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        import urllib.error, urllib.request  # here, not at the top: every fake process would pay for it

        request = urllib.request.Request(entry["url"], data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, answer = response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return {"tool": tool, "status": exc.code, "error": exc.read().decode(errors="replace"), "result": None}
        result = answer["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            return {"tool": tool, "status": status, "error": text, "result": None}
        return {"tool": tool, "status": status, "result": json.loads(text)}


def matches(expected: object, got: object) -> bool:
    """Every key of ``expected`` is in ``got`` with a matching value; lists
    and scalars compare whole."""
    if isinstance(expected, dict):
        return isinstance(got, dict) and all(k in got and matches(v, got[k]) for k, v in expected.items())
    return expected == got


def dig(obj: object, path: str) -> object:
    for part in path.split("."):
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    return obj


def main() -> None:
    # The one launcher (``tests.fakes.install``) always writes
    # ``--cli NAME --scenario FILE --record FILE -- ARGV...``; parsed by hand,
    # since argparse alone is a third of the fake's start-up.
    flags, sep, argv = sys.argv[1:7], sys.argv[7:8], sys.argv[8:]
    opts = dict(zip(flags[::2], flags[1::2]))
    if sorted(opts) != ["--cli", "--record", "--scenario"] or sep != ["--"]:
        sys.exit(f"usage: engine.py --cli NAME --scenario FILE --record FILE -- ARGV... (got {sys.argv[1:]})")
    with open(opts["--scenario"], encoding="utf-8") as f:
        scenario = json.load(f)
    Fake(opts["--cli"], scenario, opts["--record"], argv).run()

if __name__ == "__main__":
    main()
