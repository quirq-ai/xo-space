"""Local model servers: find, check, try, save. Keys live in a 0600 env file, never in the JSON or an answer."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import threading
from collections import Counter
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

import httpx

from services.cowork_agent.providers_status_lib import parse_env_file
from services.cowork_agent.storm import redact
from services.errors import ServiceError
from services.storage.atomic_write import write_text_durable
from services.storage.layout import secrets_dir, settings_dir

MIN_WINDOW = 65_536
TRY_TIMEOUT_S = 90
SAVE_DEADLINE_S = 100
MIN_TRY_S = 1         # less time than this left is too little to test a model
READ_TIMEOUT_S = 5
MAX_MODELS = 50
MAX_ID = 256
MAX_LISTED = 200      # a server's own listing past this is left out
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
TITLES = {"ollama": "Ollama", "lmstudio": "LM Studio", "vllm": "vLLM", "llamacpp": "llama.cpp",
          "other": "OpenAI-compatible server"}
PORTS = {"ollama": 11434, "lmstudio": 1234, "vllm": 8000, "llamacpp": 8080}
KNOWN = [f"http://127.0.0.1:{port}/v1" for port in PORTS.values()]
# Each kind's own endpoint, and the field its answer must carry: a page served for every path is no kind.
KIND_PROBES = [("ollama", "/api/version", "version", str), ("lmstudio", "/api/v0/models", "data", list),
               ("vllm", "/version", "version", str), ("llamacpp", "/props", "default_generation_settings", dict)]
UNREACHABLE = "XO can't reach {title} at {base_url}. Start it, or check the address."
SMALL_OLLAMA = ("Ollama runs {model} with a {n:,}-token window; agents need at least 65,536. "
                "Set OLLAMA_CONTEXT_LENGTH=65536 and restart Ollama.")
SMALL = "{title} runs {model} with a {n:,}-token window; agents need at least 65,536. Load it with a larger context."
NO_TOOLS_VLLM = ("vLLM was started without tool calling. "
                 "Restart it with --enable-auto-tool-choice --tool-call-parser <parser for this model>.")
NO_TOOLS = "{model} didn't call a tool when asked. Agents need tool calls; pick another model."
NO_TOOLS_PARSER = ("{model} didn't call a tool when asked. Restart vLLM with the --tool-call-parser for this model, "
                   "or pick another model.")
REFUSED = "{title} refused the key."
TIMED_OUT = "{title} didn't answer {model} within {seconds} seconds. Try again once the model has loaded."
HTTP_ERROR = "{title} answered HTTP {status} for {model}. Check that it can run this model."
OUT_OF_TIME = "XO ran out of time before it could test {models}. Connect fewer models at once."
NO_MODELS = "{title} has no models loaded."
PING_TOOL = {"type": "function", "function": {"name": "ping", "description": "Reply to the user.",
                                              "parameters": {"type": "object", "properties": {}}}}

_lock = threading.Lock()


class ModelServerError(ServiceError):
    pass


def normalize_base_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ModelServerError("bad_address", "Enter an HTTP or HTTPS server URL.")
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
    # localhost is saved as 127.0.0.1 so it matches the servers XO finds on its own.
    if host.rstrip(".") == "localhost":
        host = "127.0.0.1"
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
    # No proxies and no redirects: a key goes only to the host it was saved for.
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
    answers = await asyncio.gather(*(_get(client, _root(base_url) + path, _auth(key)) for _, path, _, _ in KIND_PROBES))
    return next((kind for (kind, _, field, shape), (status, body) in zip(KIND_PROBES, answers)
                 if status == 200 and isinstance(body, dict) and isinstance(body.get(field), shape)), None)


async def detect() -> list[dict]:
    taken = {server["base_url"] for server in await asyncio.to_thread(configured)}
    urls = [url for url in KNOWN if url not in taken]
    async with _client(1) as client:
        kinds = await asyncio.gather(*(_kind(client, url) for url in urls))
    return [{"base_url": url, "kind": kind, "title": TITLES[kind]} for url, kind in zip(urls, kinds) if kind]


def _auth(key: str | None) -> dict:
    return {"Authorization": f"Bearer {key}"} if key else {}


def _items(body, field: str) -> list[dict]:
    # a listing's entries; anything but a list of objects (a null, a string) is an empty listing
    found = body.get(field) if isinstance(body, dict) else None
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


async def _running_windows(client, root: str, key: str | None) -> dict:
    _, ps = await _get(client, root + "/api/ps", _auth(key))
    return {m.get("model"): m.get("context_length") for m in _items(ps, "models")}


async def _ollama_configured(client, root: str, key: str | None, model: str) -> int | None:
    # The Modelfile's num_ctx; without one the window depends on how Ollama was started, so it is unknown.
    try:
        shown = (await client.post(root + "/api/show", json={"model": model}, headers=_auth(key))).json()
        found = re.search(r"^num_ctx\s+(\d+)", shown.get("parameters") or "", re.M)
    except (httpx.HTTPError, ValueError, AttributeError, TypeError):
        found = None
    return int(found.group(1)) if found else None


def _window(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


async def _windows(client, base_url, kind, ids, key=None, listed=None) -> dict[str, int | None]:
    # Each kind's window for each model, or None where the server doesn't say.
    root, auth = _root(base_url), _auth(key)
    windows = {}
    if kind == "ollama":
        # A model in /api/ps is loaded and runs with that window; one that isn't runs with its Modelfile's.
        windows = await _running_windows(client, root, key)
        missing = [m for m in ids if _window(windows.get(m)) is None]
        for start in range(0, len(missing), 8):
            batch = missing[start:start + 8]
            configured = await asyncio.gather(*(_ollama_configured(client, root, key, m) for m in batch))
            windows.update(zip(batch, configured))
    elif kind == "lmstudio":
        _, body = await _get(client, root + "/api/v0/models", auth)
        windows = {m.get("id"): m.get("loaded_context_length") for m in _items(body, "data")}
    elif kind == "vllm":
        if listed is None:
            _, body = await _get(client, base_url + "/models", auth)
            listed = _listed(body)
        windows = {m: info.get("max_model_len") for m, info in listed.items()}
    elif kind == "llamacpp":
        _, props = await _get(client, root + "/props", auth)
        settings = props.get("default_generation_settings") if isinstance(props, dict) else None
        window = settings.get("n_ctx") if isinstance(settings, dict) else None
        windows = {m: window for m in ids}
    return {m: _window(windows.get(m)) for m in ids}


def _small_window_fix(kind: str, model: str, window: int) -> str | None:
    if window is None or window >= MIN_WINDOW:
        return None
    return (SMALL_OLLAMA if kind == "ollama" else SMALL).format(title=TITLES[kind], model=model, n=window)


def _loopback(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _check_key(key: str | None, base_url: str) -> None:
    if key and (len(key) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in key) or key != key.strip(" '\"")):
        raise ModelServerError("bad_key", "A key is one line of printable ASCII, without a leading or trailing space or quote.")
    # A key leaves this machine only over https.
    if key and base_url.startswith("http://") and not _loopback(urlsplit(base_url).hostname):
        raise ModelServerError("bad_address", "This server is on another machine and has a key, so use its https address.")


def _check_models(models: list[str] | None) -> None:
    if models is not None and len(models) > MAX_MODELS:
        raise ModelServerError("too_many_models", f"Connect at most {MAX_MODELS} models at once.")
    if any(not model or len(model) > MAX_ID for model in models or []):
        raise ModelServerError("bad_model", f"A model id is 1 to {MAX_ID} characters.")


def _listing_fix(status, body, title: str, base_url: str) -> str | None:
    if status is None:
        return UNREACHABLE.format(title=title, base_url=base_url)
    if status in (401, 403):
        return REFUSED.format(title=title)
    if status == 200 and isinstance(body, dict):
        return None
    return f"{title} answered /models with HTTP {status}. Check the address."


def _listed(body) -> dict[str, dict]:
    # Ollama answers "data": null when nothing is pulled; an id that couldn't be tried is left out
    ids = [m for m in _items(body, "data") if isinstance(m.get("id"), str) and 0 < len(m["id"]) <= MAX_ID]
    return {m["id"]: m for m in ids[:MAX_LISTED]}


async def listing(base_url: str, key: str | None, title: str, timeout: float) -> tuple[str | None, set[str]]:
    base_url = normalize_base_url(base_url)
    _check_key(key, base_url)
    async with _client(timeout) as client:
        status, body = await _get(client, base_url + "/models", _auth(key))
    fix = _listing_fix(status, body, title, base_url)
    return fix, set() if fix else set(_listed(body))


async def check(base_url: str, key: str | None, *, selected: list[str] | None = None) -> dict:
    base_url = normalize_base_url(base_url)
    _check_key(key, base_url)
    async with _client(READ_TIMEOUT_S) as client:
        kind, (status, body) = await asyncio.gather(_kind(client, base_url, key),
                                                    _get(client, base_url + "/models", _auth(key)))
        kind = kind or "other"
        title = TITLES[kind]
        result = {"base_url": base_url, "kind": kind, "title": title, "models": [], "fix": None}
        result["fix"] = _listing_fix(status, body, title, base_url)
        if result["fix"] is None:
            listed = _listed(body)
            ids = list(listed) if selected is None else [m for m in selected if m in listed]
            windows = await _windows(client, base_url, kind, ids, key, listed)
            result["models"] = [{"id": m, "window": w, "tools": None, "fix": _small_window_fix(kind, m, w)}
                                for m, w in windows.items()]
    return result


async def try_model(base_url: str, key: str | None, model: str, *, kind: str | None = None) -> dict:
    base_url = normalize_base_url(base_url)
    _check_key(key, base_url)
    _check_models([model])
    # max_tokens leaves room for a reasoning model to think before it calls the tool.
    request = {"model": model, "tools": [PING_TOOL], "tool_choice": "auto", "max_tokens": 1024,
               "messages": [{"role": "user", "content": "Call the ping tool."}]}
    if kind is None:
        async with _client(READ_TIMEOUT_S) as short:
            kind = await _kind(short, base_url, key) or "other"
    title = TITLES[kind]
    answer = {"model": model, "tools": False, "fix": None, "window": None}
    try:
        async with _client(TRY_TIMEOUT_S) as client:
            response = await client.post(base_url + "/chat/completions", json=request, headers=_auth(key))
    except httpx.TimeoutException:
        return {**answer, "fix": TIMED_OUT.format(title=title, model=model, seconds=TRY_TIMEOUT_S)}
    except httpx.HTTPError:
        return {**answer, "fix": UNREACHABLE.format(title=title, base_url=base_url)}
    if response.status_code in (401, 403):
        return {**answer, "fix": REFUSED.format(title=title)}
    # vLLM started without tool calling refuses the request and names the flag it lacks.
    if kind == "vllm" and response.status_code == 400 and "enable-auto-tool-choice" in response.text:
        return {**answer, "fix": NO_TOOLS_VLLM}
    if response.status_code >= 400:
        return {**answer, "fix": HTTP_ERROR.format(title=title, status=response.status_code, model=model)}
    try:
        calls = response.json()["choices"][0]["message"].get("tool_calls")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        calls = None
    if not calls:
        return {**answer, "fix": (NO_TOOLS_PARSER if kind == "vllm" else NO_TOOLS).format(model=model)}
    answer["tools"] = True
    # The try loaded the model, so the server now says what window it runs with.
    async with _client(READ_TIMEOUT_S) as short:
        answer["window"] = (await _windows(short, base_url, kind, [model], key))[model]
    answer["fix"] = _small_window_fix(kind, model, answer["window"])
    return answer


def _path():
    return settings_dir() / "opencode" / "model-servers.json"


def _keys_path():
    return secrets_dir() / "opencode-model-servers.env"


def configured() -> list[dict]:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))["servers"]
    except (OSError, ValueError, KeyError):
        return []


def saved() -> list[dict]:
    return snapshot()[0]


def snapshot() -> tuple[list[dict], dict[str, str]]:
    with _lock:
        env = keys()
        servers = [{**s, "provider_id": "xo-" + s["name"], "has_key": key_env(s["name"]) in env} for s in configured()]
    return servers, env


_active = Counter()
_guard = threading.Lock()


@contextmanager
def protected(env):
    # A rotated key stays redacted until the last process using it exits.
    values = set(env.values())
    with _guard:
        for value in values:
            if not _active[value]:
                redact.add_token(value)
            _active[value] += 1
    try:
        yield
    finally:
        with _guard:
            for value in values:
                _active[value] -= 1
                if not _active[value]:
                    del _active[value]
                    redact.drop_token(value)


def keys() -> dict[str, str]:
    return {name: value for name, value in parse_env_file(_keys_path()).items() if name.startswith("XO_OPENCODE_KEY_")}


def _write(servers: list[dict], env: dict[str, str]) -> None:
    # The keys go first: a crash between the two files leaves a stale key, never a server without its key.
    write_text_durable(_keys_path(), "".join(f"{name}={value}\n" for name, value in env.items()))
    write_text_durable(_path(), json.dumps({"servers": servers}, indent=2) + "\n")


async def _tried(base_url: str, key: str | None, kind: str, ids: list[str], deadline: float) -> dict[str, dict]:
    # One model at a time: each try may load a model, and loading several at once can exhaust the server's memory.
    loop = asyncio.get_running_loop()
    tried = {}
    for model in ids:
        if deadline - loop.time() < MIN_TRY_S:
            break      # the rest are not reached: they have no result
        try:
            async with asyncio.timeout_at(deadline):
                tried[model] = await try_model(base_url, key, model, kind=kind)
        except TimeoutError:
            break
    return tried


def _check_owner(servers: list[dict], name: str, base_url: str) -> None:
    for server in servers:
        if server["name"] == name and server["base_url"] != base_url:
            raise ModelServerError("name_taken", f"{name} is already connected to {server['base_url']}. "
                                   "Remove it first, or pick another name.", 409)
        if server["base_url"] == base_url and server["name"] != name:
            raise ModelServerError("url_taken", f"{base_url} is already connected as {server['name']}.", 409)


def _store(name: str, entry: dict, key: str | None) -> None:
    with _lock:
        current = configured()
        _check_owner(current, name, entry["base_url"])
        servers = [s for s in current if s["name"] != name] + [entry]
        env = keys()
        env.pop(key_env(name), None)
        if key:
            env[key_env(name)] = key
        _write(servers, env)


def _not_ready(fixes: dict[str, str | None], unreached: list[str], title: str) -> str:
    # Every reason once, and the models not reached: the answer carries only a message.
    reasons = list(dict.fromkeys(fix for fix in fixes.values() if fix))
    if unreached:
        reasons.append(OUT_OF_TIME.format(models=", ".join(unreached)))
    return " ".join(reasons) or NO_MODELS.format(title=title)


async def save(name: str, base_url: str, key: str | None, models: list[str] | None) -> dict:
    deadline = asyncio.get_running_loop().time() + SAVE_DEADLINE_S
    _check_name(name)
    base_url = normalize_base_url(base_url)
    _check_models(models)
    current = await asyncio.to_thread(configured)
    _check_owner(current, name, base_url)
    if key is None and any(s["name"] == name for s in current):
        key = (await asyncio.to_thread(keys)).get(key_env(name))
    _check_key(key, base_url)
    if models is not None:
        models = list(dict.fromkeys(models))
    try:
        async with asyncio.timeout_at(deadline):
            found = await check(base_url, key, selected=models)
    except TimeoutError:
        raise ModelServerError("not_ready", "The server took too long to list its models.") from None
    if found["fix"]:
        raise ModelServerError("not_ready", found["fix"])
    kind, title, by_id = found["kind"], found["title"], {m["id"]: m for m in found["models"]}
    explicit = models is not None
    missing = [m for m in models or [] if m not in by_id]
    if explicit and (missing or not models):
        raise ModelServerError("unknown_model", f"{title} does not list {missing[0]}." if missing else "Choose at least one model.")
    asked = models if explicit else list(by_id)
    # A window Check already knows is too small is refused without a try.
    to_try = [m for m in asked if not by_id[m]["fix"]]
    tried = await _tried(base_url, key, kind, to_try, deadline)
    fixes = {m: by_id[m]["fix"] or (tried[m]["fix"] if m in tried else None) for m in asked}
    unreached = [m for m in to_try if m not in tried]
    chosen = [m for m in tried if not fixes[m]]
    if (explicit and (unreached or any(fixes.values()))) or not chosen:
        raise ModelServerError("not_ready", _not_ready(fixes, unreached, title))
    entry = {"name": name, "base_url": base_url, "kind": kind, "title": title,
             "models": [{"id": m, "window": tried[m]["window"] or by_id[m]["window"]} for m in chosen]}
    await asyncio.to_thread(_store, name, entry, key)
    return next(s for s in await asyncio.to_thread(saved) if s["name"] == name)


def remove(name: str) -> None:
    _check_name(name)
    with _lock:
        current = configured()
        servers = [s for s in current if s["name"] != name]
        if len(servers) == len(current):
            raise ModelServerError("not_found", f"No saved server named {name}.", 404)
        env = keys()
        env.pop(key_env(name), None)
        _write(servers, env)
