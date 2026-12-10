"""Fake local model servers over httpx's mock transport."""

import httpx
from unittest import mock

from services.cowork_agent.adapters.opencode import model_servers as ms

OLLAMA, LMSTUDIO, VLLM, LLAMA = (f"http://127.0.0.1:{p}/v1" for p in (11434, 1234, 8000, 8080))


class Servers:
    """Fake local servers by port: {port: {path: json | (status, json)}}; anything else refuses the connection."""

    def __init__(self, **by_port):
        self.by_port, self.seen = {int(p[1:]): routes_ for p, routes_ in by_port.items()}, []

    def __call__(self, request):
        self.seen.append(request)
        table = self.by_port.get(request.url.port)
        if table is None:
            raise httpx.ConnectError("refused")
        answer = table.get(f"{request.method} {request.url.path}")
        if callable(answer):
            answer = answer(request)
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status, json=body) if answer is not None else httpx.Response(404, json={})


def ollama(window=None, *, loaded=None, **extra):
    models = {"data": [{"id": "qwen"}]}
    table = {"GET /api/version": {"version": "0.9"}, "GET /v1/models": models,
             "GET /api/ps": {"models": [{"model": "qwen", "context_length": loaded}] if loaded else []},
             "POST /api/show": {"parameters": f"num_ctx {window}\n" if window else ""}}
    return {**table, **extra}


def tool_call(request):
    return {"choices": [{"message": {"tool_calls": [{"function": {"name": "ping"}}]}}]}


def serve(servers):
    return mock.patch.object(ms, "_client", lambda timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(servers), timeout=timeout))
