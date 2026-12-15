import asyncio
import json
import httpx
import stat
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.cowork_agent.adapters.opencode import model_servers as ms
from routers.cowork_agent.runtimes import model_servers as routes
from services.storage.layout import secrets_dir, settings_dir
from tests.fakes.opencode.servers import LLAMA, LMSTUDIO, OLLAMA, VLLM, Servers, ollama, serve, tool_call

@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("QUIRQ_STATE_ROOT", str(tmp_path))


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
             "vllm": {**odd, "GET /version": {"version": "1"}}, "llamacpp": {**odd, "GET /props": {"default_generation_settings": {}}},
             "other": odd}
    for kind, table in cases.items():
        with serve(Servers(p9999=table)):
            result = asyncio.run(ms.check("http://localhost:9999", None))
        assert result["kind"] == kind and result["base_url"] == "http://127.0.0.1:9999/v1"


def test_a_page_served_for_every_path_is_no_kind(state):
    page = {f"GET {path}": "<!doctype html>" for _, path, _, _ in ms.KIND_PROBES}
    with serve(Servers(p8000={**page, "GET /v1/models": {"data": []}}, p8080={f"GET {path}": {} for _, path, _, _ in ms.KIND_PROBES})):
        assert asyncio.run(ms.detect()) == []
        assert asyncio.run(ms.check(VLLM, None))["kind"] == "other"


def test_an_unloaded_ollama_window_is_unknown_unless_its_modelfile_sets_one(state):
    with serve(Servers(p11434=ollama())):
        assert asyncio.run(ms.check(OLLAMA, None))["models"] == [{"id": "qwen", "window": None, "tools": None, "fix": None}]
    with serve(Servers(p11434=ollama(window=4096))):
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
    vllm = {"GET /version": {"version": "0.6"}, "GET /v1/models": {"data": [{"id": "m", "max_model_len": 100000}]}}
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
    refused = {"GET /version": {"version": "0.6"}, "POST /v1/chat/completions": (400, {"error": VLLM_NO_TOOLS})}
    with serve(Servers(p9999=refused)):
        result = asyncio.run(ms.try_model("http://127.0.0.1:9999/v1", None, "m"))
    assert result["fix"] == ("vLLM was started without tool calling. "
                             "Restart it with --enable-auto-tool-choice --tool-call-parser <parser for this model>.")


VLLM_NO_TOOLS = '"auto" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set'


def test_vllm_says_tool_calling_is_off_only_when_its_400_says_so(state):
    other = {"GET /version": {"version": "0.6"}, "POST /v1/chat/completions": (400, {"error": "max_tokens is too large"})}
    with serve(Servers(p9999=other)):
        assert asyncio.run(ms.try_model(OTHER, None, "m"))["fix"] == "vLLM answered HTTP 400 for m. Check that it can run this model."
    plain = {"GET /version": {"version": "0.6"}, "POST /v1/chat/completions": {"choices": [{"message": {"content": "hi"}}]}}
    with serve(Servers(p9999=plain)):
        assert asyncio.run(ms.try_model(OTHER, None, "m"))["fix"] == ms.NO_TOOLS_PARSER.format(model="m")


def test_unreachable_has_the_fix(state):
    with serve(Servers()):
        result = asyncio.run(ms.check(OLLAMA, None))
    assert result["models"] == [] and result["fix"] == (
        f"XO can't reach OpenAI-compatible server at {OLLAMA}. Start it, or check the address.")


def test_save_checks_only_selected_models_once(state):
    table = ollama(loaded=70000, **{"GET /v1/models": {"data": [{"id": "qwen"}, {"id": "other"}]},
                                    "POST /v1/chat/completions": tool_call})
    servers = Servers(p11434=table)
    with serve(servers):
        asyncio.run(ms.save("home", OLLAMA, None, ["qwen", "qwen"]))
    assert [r.url.path for r in servers.seen if r.method == "POST"] == ["/v1/chat/completions"]


def test_put_without_models_saves_the_ready_ones(client, state):
    table = ollama(loaded=70000, **{"GET /v1/models": {"data": [{"id": "qwen"}, {"id": "small"}]},
                                    "POST /api/show": {"parameters": "num_ctx 4096"},
                                    "GET /api/ps": {"models": [{"model": "qwen", "context_length": 70000}]},
                                    "POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        answer = client.put("/api/chat/runtimes/opencode/model-servers/home", json={"base_url": OLLAMA})
    assert answer.status_code == 200
    assert [m["id"] for m in answer.json()["models"]] == ["qwen"]
    assert ms.saved()[0]["models"] == [{"id": "qwen", "window": 70000}]


def test_key_never_in_json_or_answers(client, state, caplog):
    caplog.set_level("DEBUG")
    table = ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        answers = [client.put("/api/chat/runtimes/opencode/model-servers/home", json={"base_url": OLLAMA, "key": "s3cret-key"}),
                   client.get("/api/chat/runtimes/opencode/model-servers"),
                   client.post("/api/chat/runtimes/opencode/model-servers/check", json={"base_url": OLLAMA, "key": "s3cret-key"}),
                   client.post("/api/chat/runtimes/opencode/model-servers/try",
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
    assert (server["provider_id"], server["has_key"]) == ("xo-home", True) and "key_env" not in server


def test_remove_drops_the_server_and_its_key(state):
    table = ollama(loaded=70000, **{"POST /v1/chat/completions": tool_call})
    with serve(Servers(p11434=table)):
        asyncio.run(ms.save("my-box", OLLAMA, "k", None))
    assert ms.keys() == {"XO_OPENCODE_KEY_MY_BOX": "k"}
    ms.remove("my-box")
    assert ms.saved() == [] and ms.keys() == {}


def test_bad_name_refused(client, state):
    for name in ("Bad", "-x", "a" * 32, "a_b", "a%0A"):
        answer = client.put(f"/api/chat/runtimes/opencode/model-servers/{name}", json={"base_url": OLLAMA})
        assert answer.status_code == 400, name
    assert client.delete("/api/chat/runtimes/opencode/model-servers/Bad").status_code == 400


def test_remote_host_accepted():
    assert ms.normalize_base_url("https://GPU.example.ts.net/v1/") == "https://gpu.example.ts.net/v1"
    assert ms.normalize_base_url("http://10.0.0.5:8000") == "http://10.0.0.5:8000/v1"
    assert ms.normalize_base_url("http://localhost:11434") == OLLAMA


def loads_on_try(window):
    loaded = []

    def chat(request):
        loaded.append(1)
        return tool_call(request)
    ps = lambda request: {"models": [{"model": "qwen", "context_length": window}] if loaded else []}
    return ollama(**{"GET /api/ps": ps, "POST /v1/chat/completions": chat})


def test_try_loads_an_unloaded_ollama_model_and_save_keeps_the_loaded_window(client, state):
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.post("/api/chat/runtimes/opencode/model-servers/try", json={"base_url": OLLAMA, "model": "qwen"}).json()["window"] == 65536
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.put("/api/chat/runtimes/opencode/model-servers/home", json={"base_url": OLLAMA}).status_code == 200
    assert ms.saved()[0]["models"] == [{"id": "qwen", "window": 65536}]
    ms.remove("home")
    with serve(Servers(p11434=loads_on_try(65536))):
        assert client.put("/api/chat/runtimes/opencode/model-servers/two", json={"base_url": OLLAMA, "models": ["qwen"]}).status_code == 200
    assert ms.saved()[0]["models"] == [{"id": "qwen", "window": 65536}]


def test_an_ollama_model_that_loads_small_is_refused_with_the_fix(client, state):
    for body in ({"base_url": OLLAMA}, {"base_url": OLLAMA, "models": ["qwen"]}):
        with serve(Servers(p11434=loads_on_try(4096))):
            answer = client.put("/api/chat/runtimes/opencode/model-servers/home", json=body)
        assert answer.status_code == 400 and "OLLAMA_CONTEXT_LENGTH=65536" in answer.json()["detail"]["message"]
    assert ms.saved() == []


def test_a_big_window_model_that_fails_the_tool_try_is_not_saved(client, state):
    plain = ollama(loaded=70000, **{"POST /v1/chat/completions": {"choices": [{"message": {"content": "hi"}}]}})
    with serve(Servers(p11434=plain)):
        answer = client.put("/api/chat/runtimes/opencode/model-servers/home", json={"base_url": OLLAMA})
    assert answer.status_code == 400 and "didn't call a tool" in answer.json()["detail"]["message"]


def test_refusals_by_status_and_input(client, state):
    with serve(Servers(p11434=ollama(**{"GET /v1/models": (401, None)}))):
        assert asyncio.run(ms.check(OLLAMA, "k"))["fix"] == "Ollama refused the key."
    base = "/api/chat/runtimes/opencode/model-servers"
    assert client.post(f"{base}/check", json={"base_url": OLLAMA, "key": " k"}).status_code == 400
    assert client.put(f"{base}/home", json={"base_url": OLLAMA, "models": []}).status_code == 400
    assert client.delete(f"{base}/nothere").status_code == 404


BASE = "/api/chat/runtimes/opencode/model-servers"
OTHER = "http://127.0.0.1:9999/v1"


def other_server(**extra):
    return Servers(p9999={"GET /v1/models": {"data": [{"id": "m"}]}, "POST /v1/chat/completions": tool_call, **extra})


def test_an_other_server_with_an_unknown_window_connects_without_models(client, state):
    with serve(other_server()):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER})
    assert answer.status_code == 200 and answer.json()["models"] == [{"id": "m", "window": None}]
    assert ms.saved()[0]["kind"] == "other"


def test_a_keyed_llamacpp_server_sends_its_key_to_the_window_reads(client, state):
    table = {"GET /props": lambda r: {"default_generation_settings": {"n_ctx": 70000}} if r.headers.get("authorization") == "Bearer k" else (401, None),
             "GET /v1/models": {"data": [{"id": "m"}]}, "POST /v1/chat/completions": tool_call}
    with serve(Servers(p9999=table)):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER, "key": "k"})
    assert answer.status_code == 200 and answer.json()["models"] == [{"id": "m", "window": 70000}]


def test_an_empty_listing_has_no_models_loaded(client, state):
    with serve(Servers(p9999={"GET /v1/models": {"data": []}})):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER})
    assert (answer.status_code, answer.json()["detail"]["message"]) == (400, "OpenAI-compatible server has no models loaded.")


def test_explicit_models_are_tested_and_all_must_pass(client, state):
    table = {"GET /v1/models": {"data": [{"id": "a"}, {"id": "b"}]},
             "POST /v1/chat/completions": lambda r: tool_call(r) if json.loads(r.content)["model"] == "a" else {"choices": [{"message": {"content": "hi"}}]}}
    with serve(Servers(p9999=table)):
        failed = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["a", "b"]})
        passed = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["a"]})
    assert failed.status_code == 400 and "b didn't call a tool" in failed.json()["detail"]["message"]
    assert passed.status_code == 200 and [m["id"] for m in passed.json()["models"]] == ["a"]


def test_explicit_small_window_is_refused_without_a_try(client, state):
    table = {"GET /props": {"default_generation_settings": {"n_ctx": 8192}}, "GET /v1/models": {"data": [{"id": "m"}]}}
    with serve(Servers(p9999=table)):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["m"]})
    assert answer.status_code == 400 and "8,192-token window" in answer.json()["detail"]["message"]
    assert ms.saved() == []


def test_a_timed_out_try_has_its_own_text(state):
    def slow(request):
        raise httpx.ReadTimeout("slow")
    with serve(other_server(**{"POST /v1/chat/completions": slow})):
        result = asyncio.run(ms.try_model(OTHER, None, "m"))
    assert result["fix"] == "OpenAI-compatible server didn't answer m within 90 seconds. Try again once the model has loaded."


def test_an_http_error_try_has_its_own_text(state):
    with serve(other_server(**{"POST /v1/chat/completions": (500, {"error": "boom"})})):
        result = asyncio.run(ms.try_model(OTHER, None, "m"))
    assert result["fix"] == "OpenAI-compatible server answered HTTP 500 for m. Check that it can run this model."


def slowly(monkeypatch, seconds):
    real = ms.try_model

    async def slow(*args, **kwargs):
        await asyncio.sleep(seconds)
        return await real(*args, **kwargs)
    monkeypatch.setattr(ms, "try_model", slow)


def test_the_deadline_leaves_out_models_not_reached(state, monkeypatch):
    monkeypatch.setattr(ms, "SAVE_DEADLINE_S", 1.5)
    slowly(monkeypatch, 0.8)
    table = ollama(window=70000, **{"GET /v1/models": {"data": [{"id": "qwen"}, {"id": "b"}]}, "POST /v1/chat/completions": tool_call,
                                    "GET /api/ps": {"models": [{"model": "qwen", "context_length": 70000}, {"model": "b", "context_length": 70000}]}})
    with serve(Servers(p11434=table)):
        saved = asyncio.run(ms.save("home", OLLAMA, None, None))
    assert [m["id"] for m in saved["models"]] == ["qwen"]


def test_explicit_models_not_reached_by_the_deadline_are_not_ready(client, state, monkeypatch):
    monkeypatch.setattr(ms, "SAVE_DEADLINE_S", 0.5)
    table = {"GET /v1/models": {"data": [{"id": "a"}, {"id": "b"}]}, "POST /v1/chat/completions": tool_call}
    with serve(Servers(p9999=table)):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["a", "b"]})
    assert answer.status_code == 400
    assert answer.json()["detail"]["message"] == "XO ran out of time before it could test a, b. Connect fewer models at once."


def test_check_reads_ollama_windows_at_the_same_time(state):
    table = ollama(**{"GET /v1/models": {"data": [{"id": f"m{n}"} for n in range(12)]}})
    live, peak = [0], [0]

    async def tracked(client, root, key, model):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.05)
        live[0] -= 1
        return 70000
    with serve(Servers(p11434=table)), mock.patch.object(ms, "_ollama_configured", tracked):
        asyncio.run(ms.check(OLLAMA, None))
    assert 1 < peak[0] < 12


def test_a_name_with_another_url_is_name_taken(client, state):
    with serve(other_server()):
        assert client.put(f"{BASE}/lab", json={"base_url": OTHER}).status_code == 200
        answer = client.put(f"{BASE}/lab", json={"base_url": "http://127.0.0.1:9998/v1"})
    assert answer.status_code == 409 and answer.json()["detail"] == {
        "code": "name_taken", "message": f"lab is already connected to {OTHER}. Remove it first, or pick another name."}


def test_a_url_under_another_name_is_url_taken(client, state):
    with serve(other_server()):
        assert client.put(f"{BASE}/lab", json={"base_url": OTHER}).status_code == 200
        answer = client.put(f"{BASE}/lab2", json={"base_url": OTHER})
    assert answer.status_code == 409 and answer.json()["detail"] == {
        "code": "url_taken", "message": f"{OTHER} is already connected as lab."}


def test_the_same_name_and_url_is_an_update_that_keeps_the_key(client, state):
    with serve(other_server()):
        client.put(f"{BASE}/lab", json={"base_url": OTHER, "key": "k1"})
        again = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["m"]})
    assert again.status_code == 200 and again.json()["has_key"] is True and len(ms.saved()) == 1


def test_a_key_goes_to_another_machine_only_over_https(state):
    calls = (lambda: ms.listing("http://10.0.0.5:8000", "k", "x", 1), lambda: ms.check("http://10.0.0.5:8000", "k"),
             lambda: ms.try_model("http://gpu.example.com", "k", "m"), lambda: ms.save("lab", "http://10.0.0.5:8000", "k", None))
    for call in calls:
        with pytest.raises(ms.ModelServerError) as refused:
            asyncio.run(call())
        assert refused.value.code == "bad_address" and "https" in refused.value.message
    assert ms.saved() == []


def test_a_saved_key_is_not_reused_over_plain_http_elsewhere(client, state):
    elsewhere = "http://10.0.0.5:8000/v1"
    ms._store("lab", {"name": "lab", "base_url": elsewhere, "kind": "other", "title": "x", "models": []}, "k1")
    answer = client.put(f"{BASE}/lab", json={"base_url": elsewhere, "models": ["m"]})
    assert answer.status_code == 400 and answer.json()["detail"]["code"] == "bad_address"


def test_plain_http_is_fine_on_this_machine_or_without_a_key(client, state):
    with serve(other_server()):
        assert client.put(f"{BASE}/lab", json={"base_url": "http://localhost:9999", "key": "k1"}).status_code == 200
    for base_url in ("http://[::1]:8000/v1", "https://gpu.example.com/v1"):
        ms._check_key("k", base_url)
    ms._check_key(None, "http://10.0.0.5:8000/v1")


def test_the_store_checks_the_owner_again_under_the_lock(state):
    entry = {"name": "lab", "base_url": OTHER, "kind": "other", "title": "x", "models": []}
    ms._store("one", {**entry, "name": "one"}, None)
    with pytest.raises(ms.ModelServerError) as taken:
        ms._store("two", {**entry, "name": "two"}, None)
    assert taken.value.code == "url_taken" and taken.value.status == 409


def test_the_keys_file_is_written_before_the_servers_file(state):
    order = []
    with mock.patch.object(ms, "write_text_durable", lambda path, text: order.append(path.name)):
        ms._write([], {})
    assert order == ["opencode-model-servers.env", "model-servers.json"]


def test_check_treats_data_that_is_not_a_list_as_no_models(state):
    for data in (None, "x"):
        with serve(Servers(p11434={"GET /api/version": {"version": "0.9"}, "GET /v1/models": {"object": "list", "data": data}})):
            result = asyncio.run(ms.check(OLLAMA, None))
        assert result["models"] == [] and result["fix"] is None


def lmstudio_loads_on_try(window):
    loaded = []

    def chat(request):
        loaded.append(json.loads(request.content)["model"])
        return tool_call(request)
    listing = lambda request: {"data": [{"id": m, **({"loaded_context_length": window} if m in loaded else {})} for m in ("a", "b")]}
    return {"GET /api/v0/models": listing, "GET /v1/models": {"data": [{"id": "a"}, {"id": "b"}]}, "POST /v1/chat/completions": chat}


def test_an_lmstudio_model_loaded_by_the_try_is_saved_with_its_window(client, state):
    with serve(Servers(p1234=lmstudio_loads_on_try(70000))):
        assert client.put(f"{BASE}/studio", json={"base_url": LMSTUDIO}).status_code == 200
    assert ms.saved()[0]["models"] == [{"id": "a", "window": 70000}, {"id": "b", "window": 70000}]
    ms.remove("studio")
    with serve(Servers(p1234=lmstudio_loads_on_try(4096))):
        answer = client.put(f"{BASE}/small", json={"base_url": LMSTUDIO})
    assert answer.status_code == 400 and answer.json()["detail"]["message"] == (
        "LM Studio runs a with a 4,096-token window; agents need at least 65,536. Load it with a larger context. "
        "LM Studio runs b with a 4,096-token window; agents need at least 65,536. Load it with a larger context.")


def test_save_tries_one_model_at_a_time_on_every_kind(state, monkeypatch):
    live, peak, real = [0], [0], ms.try_model

    async def tracked(*args, **kwargs):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        try:
            await asyncio.sleep(0.02)
            return await real(*args, **kwargs)
        finally:
            live[0] -= 1
    monkeypatch.setattr(ms, "try_model", tracked)
    with serve(Servers(p1234=lmstudio_loads_on_try(70000))):
        saved = asyncio.run(ms.save("studio", LMSTUDIO, None, None))
    assert peak[0] == 1 and [m["id"] for m in saved["models"]] == ["a", "b"]


def test_a_refused_save_gives_every_reason_once_and_the_models_not_reached(client, state, monkeypatch):
    monkeypatch.setattr(ms, "SAVE_DEADLINE_S", 1.3)
    slowly(monkeypatch, 0.4)
    table = {"GET /version": {"version": "0.6"}, "GET /v1/models": {"data": [{"id": m} for m in ("a", "b", "c")]},
             "POST /v1/chat/completions": (400, {"error": VLLM_NO_TOOLS})}
    with serve(Servers(p9999=table)):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["a", "b", "c"]})
    assert answer.status_code == 400 and answer.json()["detail"]["message"] == (
        f"{ms.NO_TOOLS_VLLM} XO ran out of time before it could test b, c. Connect fewer models at once.")
    monkeypatch.setattr(ms, "SAVE_DEADLINE_S", 100)
    with serve(Servers(p9999=table)):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER})
    assert answer.json()["detail"]["message"] == ms.NO_TOOLS_VLLM


def test_model_lists_and_ids_are_capped(client, state):
    many = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": [f"m{n}" for n in range(ms.MAX_MODELS + 1)]})
    long = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["m" * (ms.MAX_ID + 1)]})
    empty = client.post(f"{BASE}/try", json={"base_url": OTHER, "model": ""})
    assert [a.json()["detail"]["code"] for a in (many, long, empty)] == ["too_many_models", "bad_model", "bad_model"]
    assert all(a.status_code == 400 for a in (many, long, empty))


def test_window_answers_of_the_wrong_type_are_unknown_windows(state):
    listing = {"GET /v1/models": {"data": [{"id": "m"}]}}
    for port, url, table in ((11434, OLLAMA, ollama(**listing, **{"GET /api/ps": {"models": None}})),
                             (1234, LMSTUDIO, {**listing, "GET /api/v0/models": {"data": None}}),
                             (8080, LLAMA, {**listing, "GET /props": ["not", "an", "object"]})):
        with serve(Servers(**{f"p{port}": table})):
            result = asyncio.run(ms.check(url, None))
        assert result["fix"] is None and result["models"][0]["window"] is None


def test_a_servers_own_listing_leaves_out_ids_it_cant_try_and_is_capped(state):
    ids = ["", "m" * (ms.MAX_ID + 1), *(f"m{n}" for n in range(ms.MAX_LISTED + 5))]
    with serve(other_server(**{"GET /v1/models": {"data": [{"id": m} for m in ids]}})):
        result = asyncio.run(ms.check(OTHER, None))
    assert [m["id"] for m in result["models"]] == [f"m{n}" for n in range(ms.MAX_LISTED)]


def test_a_try_cut_short_by_the_deadline_is_not_reached_not_slow(client, state, monkeypatch):
    monkeypatch.setattr(ms, "SAVE_DEADLINE_S", 0.1)
    monkeypatch.setattr(ms, "MIN_TRY_S", 0)
    slowly(monkeypatch, 0.3)
    with serve(other_server()):
        answer = client.put(f"{BASE}/lab", json={"base_url": OTHER, "models": ["m"]})
    assert answer.status_code == 400
    assert answer.json()["detail"]["message"] == ms.OUT_OF_TIME.format(models="m")

