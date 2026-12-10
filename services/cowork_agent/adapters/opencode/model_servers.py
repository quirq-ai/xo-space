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
SAVE_DEADLINE_S = 100
MIN_TRY_S = 1         # less time than this left is too little to test a model
READ_TIMEOUT_S = 5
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
TIMED_OUT = "{title} didn't answer {model} within {seconds} seconds. Try again once the model has loaded."
HTTP_ERROR = "{title} answered HTTP {status} for {model}. Check that it can run this model."
OUT_OF_TIME = "XO ran out of time before it could test {model}. Connect fewer models at once."
NO_MODELS = "{title} has no models loaded."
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
    if not NAME.fullmatch(name):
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
    except httpx.HTTPError:
        return None, None
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


async def _kind(client: httpx.AsyncClient, base_url: str, key: str | None = None) -> str | None:
    answers = await asyncio.gather(*(_get(client, _root(base_url) + path, _auth(key)) for _, path in KIND_PROBES))
    for (kind, _), (status, _) in zip(KIND_PROBES, answers):
        if status == 200:
            return kind
    return None


async def detect() -> list[dict]:
    taken = {server["base_url"] for server in _read()}
    urls = [url for url in KNOWN if url not in taken]
    async with _client(1) as client:
        kinds = await asyncio.gather(*(_kind(client, url) for url in urls))
    return [{"base_url": url, "kind": kind, "title": TITLES[kind]} for url, kind in zip(urls, kinds) if kind]


def _auth(key: str | None) -> dict:
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _running_windows(client, base_url: str, key: str | None = None) -> dict:
    _, ps = await _get(client, _root(base_url) + "/api/ps", _auth(key))
    return {m.get("model"): m.get("context_length") for m in (ps or {}).get("models", [])}


async def _ollama_configured(client, root: str, key: str | None, model: str) -> int:
    try:
        shown = (await client.post(root + "/api/show", json={"model": model}, headers=_auth(key))).json()
        found = re.search(r"^num_ctx\s+(\d+)", shown.get("parameters") or "", re.M)
    except (httpx.HTTPError, ValueError, AttributeError):
        found = None
    return int(found.group(1)) if found else OLLAMA_DEFAULT_WINDOW


async def _windows(client, base_url, kind, ids, listed, key=None) -> dict[str, int | None]:
    root = _root(base_url)
    if kind == "ollama":
        running, *configured = await asyncio.gather(_running_windows(client, base_url, key),
                                                    *(_ollama_configured(client, root, key, m) for m in ids))
        return {m: running.get(m) or window for m, window in zip(ids, configured)}
    if kind == "lmstudio":
        _, body = await _get(client, root + "/api/v0/models", _auth(key))
        loaded = {m.get("id"): m.get("loaded_context_length") for m in (body or {}).get("data", [])}
        return {m: loaded.get(m) for m in ids}
    if kind == "vllm":
        return {m: listed[m].get("max_model_len") for m in ids}
    if kind == "llamacpp":
        _, props = await _get(client, root + "/props", _auth(key))
        window = ((props or {}).get("default_generation_settings") or {}).get("n_ctx")
        return {m: window for m in ids}
    return {m: None for m in ids}


def _small_window_fix(kind: str, model: str, window: int) -> str | None:
    if window is None or window >= MIN_WINDOW:
        return None
    return (SMALL_OLLAMA if kind == "ollama" else SMALL).format(title=TITLES[kind], model=model, n=window)


def _check_key(key: str | None) -> None:
    if key and (len(key) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in key) or key != key.strip(" '\"")):
        raise ModelServerError("bad_key", "A key is one line of printable ASCII, without a leading or trailing space or quote.")


def _listing_fix(status, body, title: str, base_url: str) -> str | None:
    if status is None:
        return UNREACHABLE.format(title=title, base_url=base_url)
    if status in (401, 403):
        return REFUSED.format(title=title)
    if status == 200 and isinstance(body, dict):
        return None
    return f"{title} answered /models with HTTP {status}. Check the address."


def _listed(body) -> dict[str, dict]:
    # Ollama answers "data": null when nothing is pulled: anything but a list is an empty listing
    data = body.get("data")
    return {m["id"]: m for m in (data if isinstance(data, list) else []) if isinstance(m, dict) and isinstance(m.get("id"), str)}


async def listing(base_url: str, key: str | None, title: str, timeout: float) -> tuple[str | None, set[str]]:
    base_url = normalize_base_url(base_url)
    _check_key(key)
    async with _client(timeout) as client:
        status, body = await _get(client, base_url + "/models", _auth(key))
    fix = _listing_fix(status, body, title, base_url)
    return fix, set() if fix else set(_listed(body))


async def listing_fix(base_url: str, key: str | None, title: str, timeout: float) -> str | None:
    return (await listing(base_url, key, title, timeout))[0]


async def check(base_url: str, key: str | None) -> dict:
    base_url = normalize_base_url(base_url)
    _check_key(key)
    async with _client(READ_TIMEOUT_S) as client:
        kind, (status, body) = await asyncio.gather(_kind(client, base_url, key),
                                                    _get(client, base_url + "/models", _auth(key)))
        kind = kind or "other"
        title = TITLES[kind]
        result = {"base_url": base_url, "kind": kind, "title": title, "models": [], "fix": None}
        result["fix"] = _listing_fix(status, body, title, base_url)
        if result["fix"] is None:
            listed = _listed(body)
            windows = await _windows(client, base_url, kind, list(listed), listed, key)
            result["models"] = [{"id": m, "window": w, "tools": None, "fix": _small_window_fix(kind, m, w)}
                                for m, w in windows.items()]
    return result


async def try_model(base_url: str, key: str | None, model: str, *, deadline: float | None = None,
                    kind: str | None = None) -> dict:
    base_url = normalize_base_url(base_url)
    _check_key(key)
    loop = asyncio.get_running_loop()

    def within(seconds: float) -> float:
        return seconds if deadline is None else max(0.1, min(seconds, deadline - loop.time()))
    # max_tokens leaves room for a reasoning model to think before it calls the tool.
    request = {"model": model, "tools": [PING_TOOL], "tool_choice": "auto", "max_tokens": 1024,
               "messages": [{"role": "user", "content": "Call the ping tool."}]}
    if kind is None:
        async with _client(within(READ_TIMEOUT_S)) as short:
            kind = await _kind(short, base_url, key) or "other"
    title = TITLES[kind]
    answer = {"model": model, "tools": False, "fix": None, "window": None}
    wait = within(TRY_TIMEOUT_S)
    try:
        async with _client(wait) as client:
            response = await client.post(base_url + "/chat/completions", json=request, headers=_auth(key))
    except httpx.TimeoutException:
        return {**answer, "fix": TIMED_OUT.format(title=title, model=model, seconds=round(wait))}
    except httpx.HTTPError:
        return {**answer, "fix": UNREACHABLE.format(title=title, base_url=base_url)}
    if response.status_code in (401, 403):
        return {**answer, "fix": REFUSED.format(title=title)}
    if response.status_code >= 400 and not (kind == "vllm" and response.status_code == 400):
        return {**answer, "fix": HTTP_ERROR.format(title=title, status=response.status_code, model=model)}
    try:
        calls = response.json()["choices"][0]["message"].get("tool_calls")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        calls = None
    if not calls:
        return {**answer, "fix": NO_TOOLS_VLLM if kind == "vllm" else NO_TOOLS.format(model=model)}
    answer["tools"] = True
    if kind == "ollama":
        # The request loaded the model, so /api/ps now says what window it runs with.
        async with _client(within(READ_TIMEOUT_S)) as short:
            answer["window"] = (await _running_windows(short, base_url, key)).get(model)
        answer["fix"] = _small_window_fix(kind, model, answer["window"])
    return answer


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
    # The keys go first: a crash between the two files leaves a stale key, never a server without its key.
    write_text_durable(_keys_path(), "".join(f"{name}={value}\n" for name, value in env.items()))
    write_text_durable(_path(), json.dumps({"servers": servers}, indent=2) + "\n")
    # Imported here: the runtime's config will read this module.
    from services.cowork_agent.adapters.opencode.runtime import runtime
    runtime().forget_models()


async def _tried(base_url: str, key: str | None, kind: str, ids: list[str], deadline: float) -> dict[str, dict]:
    loop = asyncio.get_running_loop()

    async def attempt(model):
        # A model with too little time left is not reached: it has no result.
        if deadline - loop.time() >= MIN_TRY_S:
            return await try_model(base_url, key, model, deadline=deadline, kind=kind)
    # Each Ollama load may evict the last, so its models are tried one at a time.
    if kind == "ollama":
        results = [await attempt(m) for m in ids]
    else:
        results = await asyncio.gather(*(attempt(m) for m in ids))
    return {m: result for m, result in zip(ids, results) if result}


def _check_owner(servers: list[dict], name: str, base_url: str) -> None:
    for server in servers:
        if server["name"] == name and server["base_url"] != base_url:
            raise ModelServerError("name_taken", f"{name} is already connected to {server['base_url']}. "
                                   "Remove it first, or pick another name.", 409)
        if server["base_url"] == base_url and server["name"] != name:
            raise ModelServerError("url_taken", f"{base_url} is already connected as {server['name']}.", 409)


def _store(name: str, entry: dict, key: str | None) -> None:
    with _lock:
        current = _read()
        _check_owner(current, name, entry["base_url"])
        servers = [s for s in current if s["name"] != name] + [entry]
        env = keys()
        env.pop(key_env(name), None)
        if key:
            env[key_env(name)] = key
        _write(servers, env)


def _fix_of(model: str, info: dict, result: dict | None, *, unloaded: bool, kind: str, explicit: bool) -> str | None:
    # A window Check already knows is too small is refused without a try, except an unloaded Ollama model.
    if info["fix"] and not unloaded:
        return info["fix"]
    if result is None:
        return OUT_OF_TIME.format(model=model) if explicit else None
    return result["fix"] or _small_window_fix(kind, model, result["window"] or info["window"])


async def save(name: str, base_url: str, key: str | None, models: list[str] | None) -> dict:
    deadline = asyncio.get_running_loop().time() + SAVE_DEADLINE_S
    _check_name(name)
    base_url = normalize_base_url(base_url)
    current = await asyncio.to_thread(_read)
    _check_owner(current, name, base_url)
    if key is None and any(s["name"] == name for s in current):
        key = (await asyncio.to_thread(keys)).get(key_env(name))
    _check_key(key)
    found = await check(base_url, key)
    if found["fix"]:
        raise ModelServerError("not_ready", found["fix"])
    kind, title, by_id = found["kind"], found["title"], {m["id"]: m for m in found["models"]}
    unloaded = {m for m, info in by_id.items() if kind == "ollama" and info["window"] == OLLAMA_DEFAULT_WINDOW}
    explicit = models is not None
    missing = [m for m in models or [] if m not in by_id]
    if explicit and (missing or not models):
        raise ModelServerError("unknown_model", f"{title} does not list {missing[0]}." if missing else "Choose at least one model.")
    asked = models if explicit else list(by_id)
    tried = await _tried(base_url, key, kind, [m for m in asked if not by_id[m]["fix"] or m in unloaded], deadline)
    fixes = {m: _fix_of(m, by_id[m], tried.get(m), unloaded=m in unloaded, kind=kind, explicit=explicit) for m in asked}
    chosen = [m for m in asked if fixes[m] is None and m in tried]
    if (explicit and any(fixes.values())) or not chosen:
        refusals = [fix for fix in fixes.values() if fix] or [OUT_OF_TIME.format(model=m) for m in asked if m not in tried]
        raise ModelServerError("not_ready", refusals[0] if refusals else NO_MODELS.format(title=title))
    entry = {"name": name, "base_url": base_url, "kind": kind, "title": title,
             "models": [{"id": m, "window": tried[m]["window"] or by_id[m]["window"]} for m in chosen]}
    await asyncio.to_thread(_store, name, entry, key)
    return next(s for s in await asyncio.to_thread(saved) if s["name"] == name)


def remove(name: str) -> None:
    _check_name(name)
    with _lock:
        servers = [s for s in _read() if s["name"] != name]
        if len(servers) == len(_read()):
            raise ModelServerError("not_found", f"No saved server named {name}.", 404)
        env = keys()
        env.pop(key_env(name), None)
        _write(servers, env)
