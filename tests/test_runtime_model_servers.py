from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.cowork_agent.runtimes import model_servers as route
from services.errors import ServiceError
from services.runtime_lifecycle import registry
from services.runtime_lifecycle.contract import LifecycleError

URL = "/api/chat/runtimes/demo/model-servers"
JSON = {"content-type": "application/json"}


class Fake:
    def __init__(self):
        self.calls = []

    def saved(self):
        return [{"name": "home"}]

    async def detect(self):
        return [{"base_url": "http://x/v1"}]

    async def check(self, *args):
        self.calls.append(("check", *args))
        return {"ok": True}

    async def try_model(self, *args):
        self.calls.append(("try", *args))
        return {"window": 1}

    async def save(self, *args):
        self.calls.append(("save", *args))
        if args[0] == "boom":
            raise ServiceError("bad_thing", "It broke.", 400)
        return {"saved": args[0]}

    def remove(self, name):
        self.calls.append(("remove", name))


@pytest.fixture
def fake(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(route, "try_load_capability", lambda cap, agent=None: fake if agent == "demo" else None)

    def get(name):
        if name == "nope":
            raise LifecycleError("unknown_runtime", "No such runtime.", 404)
        return SimpleNamespace(name=name, spec=SimpleNamespace(title="Demo"))

    monkeypatch.setattr(registry, "get", get)
    return fake


@pytest.fixture
def client(fake):
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app)


def test_get_lists_saved_and_found(client):
    assert client.get(URL).json() == {"servers": [{"name": "home"}], "found": [{"base_url": "http://x/v1"}]}


def test_runtime_without_the_capability_is_404(client, fake, monkeypatch):
    monkeypatch.setattr(route, "try_load_capability", lambda cap, agent=None: None)
    answer = client.get(URL)
    assert answer.status_code == 404
    assert answer.json()["detail"] == {"code": "no_model_servers", "message": "Demo doesn't use local model servers."}


def test_unknown_runtime_is_the_registrys_refusal(client):
    answer = client.get("/api/chat/runtimes/nope/model-servers")
    assert answer.status_code == 404
    assert answer.json()["detail"]["code"] == "unknown_runtime"


@pytest.mark.parametrize("method,path", [("put", "/home"), ("delete", "/home"), ("post", "/check"), ("post", "/try")])
def test_foreign_origin_is_refused(client, fake, method, path):
    answer = client.request(method.upper(), URL + path, json={"base_url": "http://x/v1", "model": "m"},
                                     headers={"origin": "http://evil.example"})
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "same_origin_required"
    assert fake.calls == []


def test_non_json_put_is_415(client, fake):
    answer = client.put(URL + "/home", content="base_url=x", headers={"content-type": "text/plain"})
    assert answer.status_code == 415
    assert answer.json()["detail"]["code"] == "json_required"
    assert fake.calls == []


def test_service_error_keeps_status_and_message(client):
    answer = client.put(URL + "/boom", json={"base_url": "http://x/v1"})
    assert answer.status_code == 400
    assert answer.json()["detail"] == {"code": "bad_thing", "message": "It broke."}


def test_put_passes_everything_through(client, fake):
    answer = client.put(URL + "/home", json={"base_url": "http://x/v1", "key": "k", "models": ["m"]})
    assert answer.json() == {"saved": "home"}
    assert fake.calls == [("save", "home", "http://x/v1", "k", ["m"])]


def test_check_try_and_delete(client, fake):
    assert client.post(URL + "/check", json={"base_url": "u", "key": "k"}).json() == {"ok": True}
    assert client.post(URL + "/try", json={"base_url": "u", "model": "m"}).json() == {"window": 1}
    assert client.delete(URL + "/home").status_code == 200
    assert fake.calls == [("check", "u", "k"), ("try", "u", None, "m"), ("remove", "home")]
