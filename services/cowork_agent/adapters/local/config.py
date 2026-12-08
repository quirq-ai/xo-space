"""Private configuration and discovery for an OpenAI-compatible local server.

Only the configured loopback server receives its optional API key. Discovery
never sends a completion or follows redirects, and public snapshots contain
only ``api_key_set`` rather than the credential itself.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from services.storage.layout import secrets_dir

DEFAULT_BASE_URL = "http://127.0.0.1:8090/v1"
_FIELDS = frozenset({"enabled", "base_url", "model", "api_key"})
_WRITE_LOCK = threading.Lock()
_MAX_CONFIG_BYTES = 32_768
_MAX_MODELS_BYTES = 1_048_576


class LocalModelConfigError(ValueError):
    """An actionable, credential-free configuration error."""


def config_path() -> Path:
    """Keep credentials in machine state, never in the project workspace."""
    return secrets_dir() / "local-model.json"


def normalize_base_url(value: str) -> str:
    """Accept only HTTP(S) loopback roots, with an optional ``/v1`` suffix."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise LocalModelConfigError("Enter a local HTTP or HTTPS server URL.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise LocalModelConfigError("The server URL cannot contain whitespace or control characters.")
    value = value.strip()
    if any(char.isspace() for char in value):
        raise LocalModelConfigError("The server URL cannot contain whitespace or control characters.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        if (parsed.scheme not in {"http", "https"} or not host
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or port == 0):
            raise ValueError
    except ValueError:
        raise LocalModelConfigError("Use an HTTP or HTTPS URL without credentials, a query, or a fragment.") from None
    # Resolve localhost to a literal ourselves: a hosts-file change cannot
    # redirect a saved API key to a remote machine.
    if host.lower().rstrip(".") == "localhost":
        host = "127.0.0.1"
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            raise LocalModelConfigError("Local models must use localhost or a loopback IP address.") from None
        if not address.is_loopback:
            raise LocalModelConfigError("Local models must use localhost or a loopback IP address.")
        host = str(address)
    if parsed.path.rstrip("/") not in {"", "/v1"}:
        raise LocalModelConfigError("Use the server root or its /v1 URL, without /chat/completions.")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return urlunsplit((parsed.scheme, authority, "/v1", "", ""))


def _validate(values: Mapping[str, Any]) -> dict[str, Any]:
    if type(values.get("enabled")) is not bool:
        raise LocalModelConfigError("enabled must be true or false.")
    result = {"enabled": values["enabled"], "base_url": normalize_base_url(values.get("base_url"))}
    model = values.get("model", "")
    if not isinstance(model, str) or len(model) > 512 or any(ord(c) < 32 for c in model):
        raise LocalModelConfigError("model must be a model ID of at most 512 characters.")
    key = values.get("api_key", "")
    if not isinstance(key, str) or len(key) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in key):
        raise LocalModelConfigError("api_key must be a single-line ASCII string of at most 8192 characters.")
    result.update(model=model.strip(), api_key=key.strip())
    return result


def read_config() -> dict[str, Any]:
    """Read effective configuration including its key; internal callers only.

    Environment variables seed a new installation. Once saved, persisted
    settings take precedence, so clearing a key or disabling the provider
    remains effective after a restart.
    """
    values: dict[str, Any] = {
        "enabled": os.getenv("XO_LOCAL_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"},
        "base_url": os.getenv("XO_LOCAL_BASE_URL", DEFAULT_BASE_URL),
        "model": os.getenv("XO_LOCAL_MODEL", ""),
        "api_key": os.getenv("XO_LOCAL_API_KEY", ""),
    }
    path = config_path()
    try:
        if path.is_symlink():
            raise LocalModelConfigError("The local model settings file must not be a symbolic link.")
        with path.open("r", encoding="utf-8") as handle:
            raw = handle.read(_MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return _validate(values)
    except UnicodeError:
        raise LocalModelConfigError("The local model settings file is not valid UTF-8. Repair it before saving.") from None
    except OSError:
        raise LocalModelConfigError("The local model settings file could not be read. Check state folder permissions.") from None
    if len(raw) > _MAX_CONFIG_BYTES:
        raise LocalModelConfigError("The local model settings file is too large. Repair it before saving.")
    try:
        saved = json.loads(raw)
    except (ValueError, UnicodeError):
        raise LocalModelConfigError("The local model settings file is invalid JSON. Repair it before saving.") from None
    if not isinstance(saved, dict) or set(saved) - _FIELDS:
        raise LocalModelConfigError("The local model settings file has an invalid format.")
    values.update(saved)
    return _validate(values)


def _candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(candidate, Mapping) or set(candidate) - _FIELDS:
        raise LocalModelConfigError("Settings must be an object containing only enabled, base_url, model, and api_key.")
    values = read_config()
    # Omission preserves the saved key; an explicitly empty string clears it.
    values.update(candidate)
    return _validate(values)


def _public(config: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": config["enabled"],
        "base_url": config["base_url"],
        "model": config["model"],
        "api_key_set": bool(config["api_key"]),
    }


async def _list_models(config: Mapping[str, Any]) -> tuple[list[dict[str, str]], str]:
    headers = {"Authorization": f"Bearer {config['api_key']}"} if config["api_key"] else {}
    # No environment proxies and no redirects: credentials stay on loopback.
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False, follow_redirects=False) as client:
            async with client.stream("GET", config["base_url"] + "/models", headers=headers) as response:
                if response.status_code in {401, 403}:
                    return [], "The local server rejected the API key. Check its authentication settings."
                if response.status_code != 200:
                    return [], f"The local server's /models endpoint returned HTTP {response.status_code}."
                content = bytearray()
                async for part in response.aiter_bytes():
                    content.extend(part)
                    if len(content) > _MAX_MODELS_BYTES:
                        return [], "The local server returned an oversized model list."
        body = json.loads(content)
    except httpx.TimeoutException:
        return [], "The local server did not respond within 5 seconds."
    except httpx.HTTPError:
        return [], "Could not reach the local server. Start it and check its URL."
    except (ValueError, UnicodeError):
        return [], "The local server did not return a valid OpenAI-compatible model list."
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return [], "The local server did not return an OpenAI-compatible model list."
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in body["data"]:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if (not isinstance(model_id, str) or not model_id or len(model_id) > 512
                or any(ord(c) < 32 for c in model_id) or model_id in seen):
            continue
        seen.add(model_id)
        name = item.get("name")
        models.append({"id": model_id, "name": name if isinstance(name, str) and 0 < len(name) <= 512 else model_id})
    return models, "" if models else "The local server has no models loaded. Load a model and try again."


async def discover(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a sanitized settings snapshot and a bounded discovery probe."""
    effective = read_config() if config is None else _validate(config)
    try:
        models, problem = await asyncio.wait_for(_list_models(effective), timeout=5.0)
    except asyncio.TimeoutError:
        models, problem = [], "The local server did not respond within 5 seconds."
    if not problem and not effective["model"]:
        # A fresh install works with a single loaded model. This is an
        # effective selection only; discovery never rewrites saved settings.
        effective["model"] = models[0]["id"]
    if not problem and effective["model"] not in {model["id"] for model in models}:
        problem = "The selected model is not available on the local server. Select a loaded model."
    if not problem and not effective["enabled"]:
        problem = "Enable local models to use this server for chat."
    return {**_public(effective), "models": models, "health": {"usable": not bool(problem), "why_not": problem or None}}


async def test_config(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Test unsaved settings without changing the saved provider or key."""
    effective = _candidate(candidate)
    result = await discover({**effective, "enabled": True})
    # Testing connectivity is useful before enabling or saving the provider.
    # Preserve the draft's switch value while reporting its server health.
    result["enabled"] = effective["enabled"]
    return result


def _save(candidate: Mapping[str, Any]) -> dict[str, Any]:
    with _WRITE_LOCK:
        effective = _candidate(candidate)
        path = config_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A private temporary file is replaced atomically; the credential
            # never briefly inherits the process's more permissive umask.
            fd, temporary = tempfile.mkstemp(prefix=".local-model-", suffix=".tmp", dir=path.parent)
        except OSError:
            raise LocalModelConfigError("The local model settings could not be saved. Check state folder permissions.") from None
        temp_path = Path(temporary)
        try:
            os.chmod(temp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                json.dump(effective, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except OSError:
            raise LocalModelConfigError("The local model settings could not be saved. Check state folder permissions.") from None
        finally:
            if fd != -1:
                os.close(fd)
            temp_path.unlink(missing_ok=True)
        return effective


async def save_config(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Persist validated settings even if the model server is currently off."""
    return await discover(await asyncio.to_thread(_save, candidate))
