"""Exercise the real runtime wire/tool boundary with an in-process model server."""
import asyncio
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.local import runtime as local
from services.cowork_agent.adapters.local import support, tools


class Host:
    def __init__(self, allow=False):
        self.allow, self.requests = allow, []

    async def decide_permission(self, request):
        self.requests.append(request)
        return c.PermissionDecision(allow=self.allow, message="Denied for this test")


class LocalRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_coordinator_cannot_get_write_tools(self):
        spec = c.SessionSpec(cwd=str(self.root), orchestration="coordinator",
                             tools=c.ToolPolicy(preset="read_only", deny=("edit", "create", "delete")),
                             permissions=c.PermissionPolicy(mode="deny_unasked"))
        report = support.check(spec)
        self.assertEqual(report.weakest("tools.deny").enforced_by, "host")
        self.assertNotIn("write_file", [t["function"]["name"] for t in tools.definitions(spec)])
        with self.assertRaises(c.SpecRefused):
            support.check(dataclasses.replace(spec, permissions=c.PermissionPolicy(mode="bypass")))

    async def test_write_goes_through_host_and_respects_denial(self):
        spec = c.SessionSpec(cwd=str(self.root))
        host = Host()
        result = await tools.execute(spec, host, "write1", "write_file", {"path": "answer.txt", "content": "42"})
        self.assertTrue(result.is_error)
        self.assertFalse((self.root / "answer.txt").exists())
        self.assertEqual(host.requests[0].kind, "create_file")
        host.allow = True
        await tools.execute(spec, host, "write2", "write_file", {"path": "answer.txt", "content": "42"})
        self.assertEqual((self.root / "answer.txt").read_text(), "42")

    def test_paths_are_bounded_even_with_absolute_names(self):
        spec = c.SessionSpec(cwd=str(self.root / "project"))
        for name in ("../private.txt", str(self.root / "secret.txt"), ".env", ".git/config", "src/.env.local",
                     ".ENV", ".GIT/config", "id_rsa", "server.PEM", ".CODEX/config.toml", ".MCP.JSON"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                tools.path_for(spec, name)

    async def test_state_root_and_owned_metadata_are_protected(self):
        state = self.root / "my-runtime" / "state"
        with patch.object(tools, "quirq_state_dir", lambda: state):
            with self.assertRaises(ValueError):
                tools.path_for(c.SessionSpec(cwd=str(self.root)), str(state / "secrets" / "local-model.json"))
        with self.assertRaises(ValueError):
            await tools.execute(c.SessionSpec(cwd=str(self.root)), Host(True), "metadata", "write_file",
                                {"path": ".XO/project.json", "content": "{}"})

    async def test_reads_respect_host_denial(self):
        (self.root / "readme.txt").write_text("private test content")
        host = Host(False)
        answer = await tools.execute(c.SessionSpec(cwd=str(self.root)), host, "read", "read_file",
                                     {"path": "readme.txt"})
        self.assertTrue(answer.is_error)
        self.assertNotIn("private test content", answer.content)
        self.assertEqual(host.requests[0].kind, "read")

    def test_recursive_search_rechecks_resolved_files(self):
        project, sibling = self.root / "project", self.root / "outside"
        project.mkdir()
        sibling.mkdir()
        (sibling / "secret.txt").write_text("outside-scope-token")
        spec = c.SessionSpec(cwd=str(project))
        # Models a walk that followed a Windows junction and yielded its target.
        with patch.object(tools.os, "walk", return_value=iter([(str(sibling), [], ["secret.txt"])])):
            self.assertEqual(tools._search(spec, project, "outside-scope-token"), "No matches.")

    def test_schema_is_refused_when_tools_are_present(self):
        with self.assertRaises(c.SpecRefused):
            support.check(c.SessionSpec(cwd=str(self.root), output_schema={"type": "object"}))
        support.check(c.SessionSpec(cwd=str(self.root), tools=c.ToolPolicy(preset="none"),
                                   output_schema={"type": "object"}))

    def test_role_prompt_adapts_to_the_actual_terminal_protocol(self):
        server = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1/mcp",
                             terminal_tools=("reply", "update_status"))
        prompt = local.system_prompt(c.SessionSpec(cwd=str(self.root), mcp_servers=(server,),
                    system_prompt=c.SystemPrompt(text="Start with update_status, then do the work.")))
        self.assertIn("xo_comms/reply", prompt)
        self.assertIn("xo_comms/update_status", prompt)
        self.assertNotIn("xo_comms/report", prompt)
        self.assertIn("Finish real file work", prompt)
        self.assertIn("overrides the role's initial-progress sequence", prompt)
        self.assertIn("native CLI subagents", prompt)
        self.assertIn("create_task", prompt)
        self.assertGreater(prompt.index("Local runtime protocol"), prompt.index("Start with update_status"))

    async def test_stream_calls_real_mcp_and_stops_after_terminal_tool(self):
        requests = []
        secret = "do-not-record-this-key"

        def respond(request):
            body = json.loads(request.content)
            requests.append((str(request.url), body, dict(request.headers)))
            if request.url.path == "/mcp/space-comms":
                self.assertEqual(request.headers["authorization"], "Bearer comms-token")
                if body["method"] == "initialize":
                    result = {"protocolVersion": "2025-03-26", "capabilities": {}}
                elif body["method"] == "tools/list":
                    result = {"tools": [{"name": "post_message", "description": "Post a reply",
                                        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
                else:
                    self.assertEqual(body["params"], {"name": "post_message", "arguments": {"text": "Local reply"}})
                    result = {"content": [{"type": "text", "text": '{"message_id":"real"}'}]}
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
            self.assertEqual(request.headers["authorization"], f"Bearer {secret}")
            self.assertNotIn("comms-token", request.content.decode())
            packets = [
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call1", "function": {
                    "name": "mcp0_0_post_message", "arguments": '{"text":'}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"Local reply"}'}}]}}]},
                {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 10}},
            ]
            return httpx.Response(200, text="".join("data: " + json.dumps(p) + "\n\n" for p in packets)
                                  + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})

        original_client = httpx.AsyncClient
        factory = lambda **kw: original_client(transport=httpx.MockTransport(respond), **kw)
        server = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1:8000/mcp/space-comms",
                             bearer_env="TOKEN", env={"TOKEN": "comms-token"}, auto_approve=True,
                             terminal_tools=("post_message",))
        spec = c.SessionSpec(cwd=str(self.root), mcp_servers=(server,))
        settings = {"base_url": "http://127.0.0.1:8090/v1", "model": "qwen-test", "api_key": secret}
        with patch.object(local.httpx, "AsyncClient", factory), patch.object(local, "quirq_state_dir", lambda: self.root):
            session = local.LocalSession(spec, Host(), "our-session", settings)
            await session.send(c.UserInput(text="Hello"))
            await session._task
            await session.close()
            events = [event async for event in session.events()]
            self.assertTrue(any(isinstance(e, c.ToolFinished) and e.status == "ok" for e in events))
            self.assertEqual([e.status for e in events if isinstance(e, c.TurnFinished)], ["completed"])
            self.assertEqual(sum(isinstance(e, c.SessionIdle) for e in events), 1)
            self.assertEqual(sum(url.endswith("/chat/completions") for url, *_ in requests), 1)
            saved = local._load(session.native_id)
            self.assertNotIn(secret, json.dumps(saved))
            self.assertNotIn("comms-token", json.dumps(saved))
            resumed = local.LocalSession(dataclasses.replace(spec, resume=session.native_id), Host(), "resumed", settings)
            self.assertEqual(resumed._history, session._history)
            await resumed.close()

    async def test_interrupt_emits_finished_and_idle(self):
        entered = asyncio.Event()
        session = local.LocalSession(c.SessionSpec(cwd=str(self.root), persist=False), Host(), "interrupted",
                                     {"base_url": "http://127.0.0.1:8090/v1", "model": "test"})

        async def delayed(*_args):
            entered.set()
            await asyncio.Future()

        with patch.object(session, "_completion", delayed):
            await session.send(c.UserInput(text="Wait"))
            await entered.wait()
            await session.interrupt()
            await session.close()
            events = [event async for event in session.events()]
        self.assertEqual([e.status for e in events if isinstance(e, c.TurnFinished)], ["interrupted"])
        self.assertEqual(sum(isinstance(e, c.SessionIdle) for e in events), 1)

    async def test_http_errors_never_echo_upstream_body_or_key(self):
        original_client = httpx.AsyncClient
        factory = lambda **kw: original_client(transport=httpx.MockTransport(
            lambda _req: httpx.Response(401, text="secret-key private upstream response")), **kw)
        session = local.LocalSession(c.SessionSpec(cwd=str(self.root), persist=False), Host(), "failure",
                                     {"base_url": "http://127.0.0.1:8090/v1", "model": "test", "api_key": "secret-key"})
        with patch.object(local.httpx, "AsyncClient", factory):
            await session.send(c.UserInput(text="Hello"))
            await session._task
            await session.close()
            events = [event async for event in session.events()]
        error = next(e for e in events if isinstance(e, c.Error))
        self.assertIn("HTTP 401", error.message)
        self.assertNotIn("secret-key", error.message)

    async def test_explicit_mcp_ask_beats_auto_approve(self):
        server = c.McpServer(name="xo_comms", transport="http", url="http://127.0.0.1/mcp",
                             auto_approve=True, terminal_tools=("post_message",))
        host = Host(False)
        session = local.LocalSession(c.SessionSpec(cwd=str(self.root), persist=False,
                    tools=c.ToolPolicy(ask=("mcp:xo_comms/*",))), host, "ask", {"model": "test"})
        session._catalog["post"] = ("mcp", "post_message", server)
        answer, terminal = await session._tool(None, {"id": "ask1", "function": {
            "name": "post", "arguments": '{"text":"hello"}'}})
        self.assertTrue(answer.is_error)
        self.assertFalse(terminal)
        self.assertEqual(host.requests[0].mcp, ("xo_comms", "post_message"))
        await session.close()


if __name__ == "__main__":
    unittest.main()
