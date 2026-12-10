import asyncio
import json
import stat
from unittest import mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.cowork_agent.adapters.opencode import model_servers as ms
from services.cowork_agent.adapters.opencode import routes
from services.cowork_agent.adapters.opencode.runtime import runtime
from services.storage.layout import secrets_dir, settings_dir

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


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("QUIRQ_STATE_ROOT", str(tmp_path))
    with mock.patch.object(runtime(), "forget_models") as forget:
        yield forget


def serve(servers):
    return mock.patch.object(ms, "_client", lambda timeout: httpx.AsyncClient(
        transport=httpx.MockTransport(servers), timeout=timeout))


@pytest.fixture
def client(state):
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def test_detect_finds_running_servers_only(state):
    with serve(Servers(p11434=ollama(), p8000={"GET /version": {"version": "0.6"}})):
        found = asyncio.run(ms.detect())
    assert found == [{"base_url": OLLAMA, "kind": "ollama", "title": "Ollama"},
                     {"base_url": VLLM, "kind": "vllm", "title": "vLLM"}]


def test_detect_skips_saved_servers(state):
    with serve(Servers(p11434=ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call}))):
        asyncio.run(ms.save("home", OLLAMA, "", None))
        assert ms.saved()[0]["base_url"] == OLLAMA
        assert asyncio.run(ms.detect()) == []


def test_kind_from_the_servers_own_endpoints(state):
    odd = {"GET /v1/models": {"data": [{"id": "m"}]}}
    cases = {"ollama": ollama(), "lmstudio": {**odd, "GET /api/v0/models": {"data": []}},
             "vllm": {**odd, "GET /version": {"version": "1"}}, "llamacpp": {**odd, "GET /props": {}},
             "other": odd}
    for kind, table in cases.items():
        with serve(Servers(p9999=table)):
            result = asyncio.run(ms.check("http://localhost:9999", None))
        assert result["kind"] == kind and result["base_url"] == "http://127.0.0.1:9999/v1"


def test_ollama_default_window_is_not_ready(state):
    with serve(Servers(p11434=ollama())):
        result = asyncio.run(ms.check(OLLAMA, None))
    assert result["models"][0]["window"] == 4096
    assert result["models"][0]["fix"] == ("Ollama runs qwen with a 4,096-token window; agents need at least 65,536. "
                                          "Set OLLAMA_CONTEXT_LENGTH=65536 and restart Ollama.")


def test_loaded_window_wins(state):
    with serve(Servers(p11434=ollama(window=8192, loaded=131072))):
        assert (asyncio.run(ms.check(OLLAMA, None)))["models"][0]["window"] == 131072
    with serve(Servers(p11434=ollama(window=8192))):
        assert (asyncio.run(ms.check(OLLAMA, None)))["models"][0]["window"] == 8192
    lms = {"GET /api/v0/models": {"data": [{"id": "m", "loaded_context_length": 32768}]},
           "GET /v1/models": {"data": [{"id": "m"}]}}
    vllm = {"GET /version": {}, "GET /v1/models": {"data": [{"id": "m", "max_model_len": 100000}]}}
    llama = {"GET /props": {"default_generation_settings": {"n_ctx": 70000}}, "GET /v1/models": {"data": [{"id": "m"}]}}
    for table, window in ((lms, 32768), (vllm, 100000), (llama, 70000)):
        with serve(Servers(p9999=table)):
            assert (asyncio.run(ms.check("http://127.0.0.1:9999/v1", None)))["models"][0]["window"] == window
    with serve(Servers(p9999=lms)):
        fix = (asyncio.run(ms.check("http://127.0.0.1:9999/v1", None)))["models"][0]["fix"]
    assert fix == ("LM Studio runs m with a 32,768-token window; agents need at least 65,536. "
                   "Load it with a larger context.")


def test_try_model_sees_tool_calls(state):
    table = ollama(**{"POST /v1/chat/completions": tool_call})
    servers = Servers(p11434=table)
    with serve(servers):
        assert asyncio.run(ms.try_model(OLLAMA, None, "qwen")) == {"model": "qwen", "tools": True, "fix": None, "window": None}
    body = json.loads(next(r for r in servers.seen if r.method == "POST").content)
    assert body["model"] == "qwen" and len(body["tools"]) == 1
    plain = ollama(**{"POST /v1/chat/completions": {"choices": [{"message": {"content": "hi"}}]}})
    with serve(Servers(p11434=plain)):
        result = asyncio.run(ms.try_model(OLLAMA, None, "qwen"))
    assert result == {"model": "qwen", "tools": False, "window": None,
                      "fix": "qwen didn't call a tool when asked. Agents need tool calls; pick another model."}
    refused = {"GET /version": {}, "POST /v1/chat/completions": (400, {"error": "auto tool choice requires"})}
    with serve(Servers(p9999=refused)):
        result = asyncio.run(ms.try_model("http://127.0.0.1:9999/v1", None, "m"))
    assert result["fix"] == ("vLLM was started without tool calling. "
                             "Restart it with --enable-auto-tool-choice --tool-call-parser <parser for this model>.")


def test_unreachable_has_the_fix(state):
    with serve(Servers()):
        result = asyncio.run(ms.check(OLLAMA, None))
    assert result["models"] == [] and result["fix"] == (
        f"XO can't reach OpenAI-compatible server at {OLLAMA}. Start it, or check the address. "
        "XO looks on the machine it runs on.")


def test_bad_key_has_the_fix(state):
    table = ollama(**{"GET /v1/models": (401, {"error": "no"})})
    with serve(Servers(p11434=table)):
        result = asyncio.run(ms.check(OLLAMA, "wrong"))
    assert result["fix"] == "Ollama refused the key."


def test_put_without_models_saves_the_ready_ones(client, state):
    table = ollama(loaded=70000, **{"GET /v1/models": {"data": [{"id": "qwen"}, {"id": "small"}]},
                                    "POST /api/show": {"parameters": "num_ctx 4096"},
                                    "GET /api/ps": {"models": [{"model": "qwen", "context_length": 70000}]},
                                    "POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        answer = client.put("/api/agents/opencode/local-models/home", json={"base_url": OLLAMA})
    assert answer.status_code == 200
    assert [m["id"] for m in answer.json()["models"]] == ["qwen"]
    assert ms.saved()[0]["models"] == [{"id": "qwen", "window": 70000}]
    with serve(Servers(p11434=ollama(**{"POST /v1/chat/completions": tool_call}))):
        none = client.put("/api/agents/opencode/local-models/other", json={"base_url": OLLAMA})
    assert none.status_code == 400 and "OLLAMA_CONTEXT_LENGTH=65536" in none.json()["detail"]["message"]


def test_key_never_in_json_or_answers(client, state, caplog):
    caplog.set_level("DEBUG")
    table = ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        answers = [client.put("/api/agents/opencode/local-models/home", json={"base_url": OLLAMA, "key": "s3cret-key"}),
                   client.get("/api/agents/opencode/local-models"),
                   client.post("/api/agents/opencode/local-models/check", json={"base_url": OLLAMA, "key": "s3cret-key"}),
                   client.post("/api/agents/opencode/local-models/try",
                               json={"base_url": OLLAMA, "key": "s3cret-key", "model": "qwen"})]
    assert all(a.status_code == 200 and "s3cret-key" not in a.text for a in answers)
    assert answers[0].json()["has_key"] is True
    assert "s3cret-key" not in caplog.text
    config = settings_dir() / "opencode" / "model-servers.json"
    assert "s3cret-key" not in config.read_text()
    keys = secrets_dir() / "opencode-model-servers.env"
    assert keys.read_text() == "XO_OPENCODE_KEY_HOME=s3cret-key\n" and ms.keys() == {"XO_OPENCODE_KEY_HOME": "s3cret-key"}
    assert stat.S_IMODE(config.stat().st_mode) == 0o600 and stat.S_IMODE(keys.stat().st_mode) == 0o600
    server = ms.saved()[0]
    assert (server["provider_id"], server["key_env"], server["has_key"]) == ("xo-home", "XO_OPENCODE_KEY_HOME", True)


def test_save_and_remove_drop_the_models_cache(state):
    table = ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        asyncio.run(ms.save("my-box", OLLAMA, "k", None))
    assert state.call_count == 1 and ms.keys() == {"XO_OPENCODE_KEY_MY_BOX": "k"}
    ms.remove("my-box")
    assert state.call_count == 2 and ms.saved() == [] and ms.keys() == {}


def test_bad_name_refused(client, state):
    for name in ("Bad", "-x", "a" * 32, "a_b", "a%0A"):
        answer = client.put(f"/api/agents/opencode/local-models/{name}", json={"base_url": OLLAMA})
        assert answer.status_code == 400, name
    assert client.delete("/api/agents/opencode/local-models/Bad").status_code == 400
    assert client.post("/api/agents/opencode/local-models/check", json={"base_url": "http://example.com/v1"}).status_code == 400


def loads_on_try(window):
    loaded = []

    def chat(request):
        loaded.append(1)
        return tool_call(request)
    ps = lambda request: {"models": [{"model": "qwen", "context_length": window}] if loaded else []}
    return ollama(**{"GET /api/ps": ps, "POST /v1/chat/completions": chat})


def test_try_loads_an_unloaded_ollama_model_and_save_keeps_the_loaded_window(client, state):
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.post("/api/agents/opencode/local-models/try", json={"base_url": OLLAMA, "model": "qwen"}).json()["window"] == 65536
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.put("/api/agents/opencode/local-models/home", json={"base_url": OLLAMA}).status_code == 200
    assert ms.saved()[0]["models"] == [{"id": "qwen", "window": 65536}]
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.put("/api/agents/opencode/local-models/two", json={"base_url": OLLAMA, "models": ["qwen"]}).status_code == 200
    assert ms.saved()[1]["models"] == [{"id": "qwen", "window": 65536}]


def test_an_ollama_model_that_loads_small_is_refused_with_the_fix(client, state):
    for body in ({"base_url": OLLAMA}, {"base_url": OLLAMA, "models": ["qwen"]}):
        with serve(Servers(p11434=loads_on_try(4096))):
            answer = client.put("/api/agents/opencode/local-models/home", json=body)
        assert answer.status_code == 400 and "OLLAMA_CONTEXT_LENGTH=65536" in answer.json()["detail"]["message"]
    assert ms.saved() == []


def test_a_big_window_model_that_fails_the_tool_try_is_not_saved(client, state):
    plain = ollama(loaded=70000, **{"POST /v1/chat/completions": {"choices": [{"message": {"content": "hi"}}]}})
    with serve(Servers(p11434=plain)):
        answer = client.put("/api/agents/opencode/local-models/home", json={"base_url": OLLAMA})
    assert answer.status_code == 400 and "didn't call a tool" in answer.json()["detail"]["message"]


def test_refusals_by_status_and_input(client, state):
    with serve(Servers(p11434=ollama(**{"GET /v1/models": (401, None)}))):
        assert asyncio.run(ms.check(OLLAMA, "k"))["fix"] == "Ollama refused the key."
    base = "/api/agents/opencode/local-models"
    assert client.post(f"{base}/check", json={"base_url": OLLAMA, "key": " k"}).status_code == 400
    assert client.put(f"{base}/home", json={"base_url": OLLAMA, "models": []}).status_code == 400
    assert client.delete(f"{base}/nothere").status_code == 404
