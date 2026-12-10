"""Local model servers: find, check, try, save. Keys live in a 0600 env file, never in the JSON or an answer."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import threading
from urllib.parse import urlsplit, urlunsplit

import httpx

from services.cowork_agent.providers_status_lib import parse_env_file
from services.errors import ServiceError
from services.storage.atomic_write import write_text_durable
from services.storage.layout import secrets_dir, settings_dir

MIN_WINDOW = 65_536
OLLAMA_DEFAULT_WINDOW = 4096
TRY_TIMEOUT_S = 90
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
TITLES = {"ollama": "Ollama", "lmstudio": "LM Studio", "vllm": "vLLM", "llamacpp": "llama.cpp",
          "other": "OpenAI-compatible server"}
KNOWN = [f"http://127.0.0.1:{port}/v1" for port in (11434, 1234, 8000, 8080)]
KIND_PROBES = [("ollama", "/api/version"), ("lmstudio", "/api/v0/models"), ("vllm", "/version"), ("llamacpp", "/props")]
UNREACHABLE = "XO can't reach {title} at {base_url}. Start it, or check the address. XO looks on the machine it runs on."
SMALL_OLLAMA = ("Ollama runs {model} with a {n:,}-token window; agents need at least 65,536. "
                "Set OLLAMA_CONTEXT_LENGTH=65536 and restart Ollama.")
SMALL = "{title} runs {model} with a {n:,}-token window; agents need at least 65,536. Load it with a larger context."
NO_TOOLS_VLLM = ("vLLM was started without tool calling. "
                 "Restart it with --enable-auto-tool-choice --tool-call-parser <parser for this model>.")
NO_TOOLS = "{model} didn't call a tool when asked. Agents need tool calls; pick another model."
REFUSED = "{title} refused the key."
PING_TOOL = {"type": "function", "function": {"name": "ping", "description": "Reply to the user.",
                                              "parameters": {"type": "object", "properties": {}}}}

_lock = threading.Lock()


class ModelServerError(ServiceError):
    pass


def normalize_base_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ModelServerError("bad_address", "Enter a local HTTP or HTTPS server URL.")
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ModelServerError("bad_address", "The server URL cannot contain whitespace or control characters.")
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
        if (parsed.scheme not in {"http", "https"} or not host or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or port == 0):
            raise ValueError
    except ValueError:
        raise ModelServerError("bad_address", "Use an HTTP or HTTPS URL without credentials, a query, or a fragment.") from None
    # Resolve localhost to a literal ourselves: a hosts-file change cannot send a saved key to another machine.
    if host.lower().rstrip(".") == "localhost":
        host = "127.0.0.1"
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is None or not address.is_loopback:
            raise ModelServerError("bad_address", "Local models must use localhost or a loopback IP address.")
        host = str(address)
    if parsed.path.rstrip("/") not in {"", "/v1"}:
        raise ModelServerError("bad_address", "Use the server root or its /v1 URL, without /chat/completions.")
    authority = f"[{host}]" if ":" in host else host
    return urlunsplit((parsed.scheme, authority + (f":{port}" if port is not None else ""), "/v1", "", ""))


def _check_name(name: str) -> str:
    if not NAME.match(name):
        raise ModelServerError("bad_name", "A name is lowercase letters, digits and dashes, starting with a letter or digit, up to 31 characters.")
    return name


def key_env(name: str) -> str:
    return "XO_OPENCODE_KEY_" + name.upper().replace("-", "_")


def _client(timeout: float) -> httpx.AsyncClient:
    # No proxies and no redirects: a key stays on loopback.
    return httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)


def _root(base_url: str) -> str:
    return base_url.removesuffix("/v1")


async def _get(client: httpx.AsyncClient, url: str, headers: dict | None = None):
    try:
        response = await client.get(url, headers=headers)
        return response.status_code, response.json()
    except (httpx.HTTPError, ValueError):
        return None, None


async def _kind(client: httpx.AsyncClient, base_url: str) -> str | None:
    answers = await asyncio.gather(*(_get(client, _root(base_url) + path) for _, path in KIND_PROBES))
    for (kind, _), (status, _) in zip(KIND_PROBES, answers):
        if status == 200:
            return kind
    return None


async def detect() -> list[dict]:
    taken = {server["base_url"] for server in saved()}
    async with _client(1) as client:
        kinds = await asyncio.gather(*(_kind(client, url) for url in KNOWN))
    return [{"base_url": url, "kind": kind, "title": TITLES[kind]}
            for url, kind in zip(KNOWN, kinds) if kind and url not in taken]


def _auth(key: str | None) -> dict:
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _windows(client, base_url, kind, ids, listed) -> dict[str, int | None]:
    root = _root(base_url)
    if kind == "ollama":
        _, ps = await _get(client, root + "/api/ps")
        running = {m.get("model"): m.get("context_length") for m in (ps or {}).get("models", [])}

        async def configured(model):
            try:
                shown = (await client.post(root + "/api/show", json={"model": model})).json()
                found = re.search(r"^num_ctx\s+(\d+)", shown.get("parameters") or "", re.M)
            except (httpx.HTTPError, ValueError):
                found = None
            return int(found.group(1)) if found else OLLAMA_DEFAULT_WINDOW
        return {m: running.get(m) or await configured(m) for m in ids}
    if kind == "lmstudio":
        _, body = await _get(client, root + "/api/v0/models")
        loaded = {m.get("id"): m.get("loaded_context_length") for m in (body or {}).get("data", [])}
        return {m: loaded.get(m) for m in ids}
    if kind == "vllm":
        return {m: listed[m].get("max_model_len") for m in ids}
    if kind == "llamacpp":
        _, props = await _get(client, root + "/props")
        window = ((props or {}).get("default_generation_settings") or {}).get("n_ctx")
        return {m: window for m in ids}
    return {m: None for m in ids}


def _small_window_fix(kind: str, model: str, window: int) -> str | None:
    if window is None or window >= MIN_WINDOW:
        return None
    return (SMALL_OLLAMA if kind == "ollama" else SMALL).format(title=TITLES[kind], model=model, n=window)


async def check(base_url: str, key: str | None) -> dict:
    base_url = normalize_base_url(base_url)
    async with _client(5) as client:
        kind, (status, body) = await asyncio.gather(_kind(client, base_url),
                                                    _get(client, base_url + "/models", _auth(key)))
        kind = kind or "other"
        title = TITLES[kind]
        result = {"base_url": base_url, "kind": kind, "title": title, "models": [], "fix": None}
        if status is None:
            result["fix"] = UNREACHABLE.format(title=title, base_url=base_url)
        elif status in (401, 403):
            result["fix"] = REFUSED.format(title=title)
        elif status == 200 and isinstance(body, dict):
            listed = {m["id"]: m for m in body.get("data", []) if isinstance(m, dict) and isinstance(m.get("id"), str)}
            windows = await _windows(client, base_url, kind, list(listed), listed)
            result["models"] = [{"id": m, "window": w, "tools": None, "fix": _small_window_fix(kind, m, w)}
                                for m, w in windows.items()]
        else:
            result["fix"] = f"{title} answered /models with HTTP {status}. Check the address."
    return result


async def try_model(base_url: str, key: str | None, model: str) -> dict:
    base_url = normalize_base_url(base_url)
    request = {"model": model, "tools": [PING_TOOL], "tool_choice": "auto", "max_tokens": 64,
               "messages": [{"role": "user", "content": "Call the ping tool."}]}
    async with _client(TRY_TIMEOUT_S) as client:
        kind = await _kind(client, base_url) or "other"
        title = TITLES[kind]
        try:
            response = await client.post(base_url + "/chat/completions", json=request, headers=_auth(key))
        except httpx.HTTPError:
            return {"model": model, "tools": False, "fix": UNREACHABLE.format(title=title, base_url=base_url)}
    if response.status_code in (401, 403):
        return {"model": model, "tools": False, "fix": REFUSED.format(title=title)}
    try:
        calls = response.json()["choices"][0]["message"].get("tool_calls")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        calls = None
    if calls:
        return {"model": model, "tools": True, "fix": None}
    fix = NO_TOOLS_VLLM if kind == "vllm" else NO_TOOLS.format(model=model)
    return {"model": model, "tools": False, "fix": fix}


def _path():
    return settings_dir() / "opencode" / "model-servers.json"


def _keys_path():
    return secrets_dir() / "opencode-model-servers.env"


def _read() -> list[dict]:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))["servers"]
    except (OSError, ValueError, KeyError):
        return []


def saved() -> list[dict]:
    env = keys()
    return [{**server, "provider_id": "xo-" + server["name"], "key_env": key_env(server["name"]),
             "has_key": key_env(server["name"]) in env} for server in _read()]


def keys() -> dict[str, str]:
    return {name: value for name, value in parse_env_file(_keys_path()).items() if name.startswith("XO_OPENCODE_KEY_")}


def _write(servers: list[dict], env: dict[str, str]) -> None:
    write_text_durable(_path(), json.dumps({"servers": servers}, indent=2) + "\n")
    write_text_durable(_keys_path(), "".join(f"{name}={value}\n" for name, value in env.items()))
    # Imported here: the runtime's config will read this module.
    from services.cowork_agent.adapters.opencode.runtime import runtime
    runtime().forget_models()


async def save(name: str, base_url: str, key: str | None, models: list[str] | None) -> dict:
    _check_name(name)
    base_url = normalize_base_url(base_url)
    current = {s["name"]: s for s in saved()}
    if key is None and name in current and current[name]["base_url"] == base_url:
        key = keys().get(key_env(name))
    if key is not None and (len(key) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in key)):
        raise ModelServerError("bad_key", "A key is one line of printable ASCII.")
    found = await check(base_url, key)
    if found["fix"]:
        raise ModelServerError("not_ready", found["fix"])
    by_id = {m["id"]: m for m in found["models"]}
    if models is not None:
        unknown = [m for m in models if m not in by_id]
        if unknown:
            raise ModelServerError("unknown_model", f"{found['title']} does not list {unknown[0]}.")
        chosen = models
    else:
        big = [m["id"] for m in found["models"] if (m["window"] or 0) >= MIN_WINDOW]
        tried = await asyncio.gather(*(try_model(base_url, key, m) for m in big))
        chosen = [t["model"] for t in tried if t["tools"]]
        if not chosen:
            fixes = [t["fix"] for t in tried] or [m["fix"] for m in found["models"] if m["fix"]]
            raise ModelServerError("not_ready", fixes[0] if fixes else f"{found['title']} has no models loaded.")
    entry = {"name": name, "base_url": base_url, "kind": found["kind"], "title": found["title"],
             "models": [{"id": m, "window": by_id[m]["window"]} for m in chosen]}
    with _lock:
        servers = [s for s in _read() if s["name"] != name] + [entry]
        env = keys()
        env.pop(key_env(name), None)
        if key:
            env[key_env(name)] = key
        _write(servers, env)
    return next(s for s in saved() if s["name"] == name)


def remove(name: str) -> None:
    _check_name(name)
    with _lock:
        servers = [s for s in _read() if s["name"] != name]
        if len(servers) == len(_read()):
            raise ModelServerError("not_found", f"No saved server named {name}.")
        env = keys()
        env.pop(key_env(name), None)
        _write(servers, env)
