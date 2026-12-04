"""Validated machine-local runtime configuration and diagnostics.

Secrets and runtime controls are deliberately separate:

* ``secrets.env`` contains write-only credentials.
* ``runtime.env`` contains a small allowlisted set of non-secret controls.

Both live below the machine-local Quirq state root (``settings/runtime.env``
and ``secrets/secrets.env``), never inside a project's portable ``.xo``
directory. Runtime controls are read at process startup, so
changing them produces a truthful ``restart_required`` state instead of
pretending import-time configuration changed live. The one exception is the
agent: choosing a runtime writes the Space setting (the runtime policy's
``default``) and applies at once; ``AGENT_NAME`` is written only when the
Space's own agent changes to or from an exception, which needs a restart.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

from services.cowork_agent.local_state import quirq_state_dir
from services.storage.layout import secrets_dir, settings_dir
from services.cowork_agent.project_layout import xo_projects_root
from services.cowork_agent.registry import agent_env
from services.cowork_agent.registry.agent_env import load_env_entries
from services.cowork_agent.registry.agent_registry import (
    all_agents, default_runtime, get_active_agent, preferred_runtime, runtimes,
)
from services.errors import ServiceError
from services.runtime_lifecycle.registry import cli_installed


RUNTIME_CONFIG_KEYS = frozenset(
    {
        "AGENT_NAME",
        "QUIRQ_WATCHER_ENABLED",
        "QUIRQ_WATCHER_INTERVAL_SECONDS",
        "QUIRQ_WATCHER_SOURCE_MODE",
    }
)
ROOT_CONFIG_KEYS = frozenset({"XO_PROJECTS_ROOT", "QUIRQ_STATE_ROOT"})
# The canonical one-liner from the website, not a raw GitHub URL: the site
# bootstrapper follows repo renames and branch selection, so this string
# cannot rot the way a hardcoded raw.githubusercontent.com path did.
INSTALL_COMMAND = "curl -fsSL https://quirq.ai/install | sh"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_SESSION_SCAN_CAP = 10_000
_AGENT_HEALTH_TIMEOUT_SECONDS = 5.0
REPO_ROOT = Path(__file__).resolve().parents[2]
NATIVE_PID_FILE = Path("/tmp/xo-space.pid")  # cowork-api.sh's process manager


def restart_mode() -> str:
    """Only restart a supervisor-managed process or our native runner.

    The native pid can be the server itself or its bash wrapper. A stale
    pid file (or another checkout's server) must not enable process control.
    Reload workers are foreground development processes, not managed servers.
    """
    if _as_bool(os.getenv("UVICORN_RELOAD"), default=False):
        return "foreground"
    if _as_bool(os.getenv("QUIRQ_MANAGED_CONTAINER"), default=False):
        return "managed"
    return "native" if native_restart_pid() is not None else "foreground"


def native_restart_pid() -> int | None:
    """The PID owned by this native server's runner, checked again on restart."""
    script = REPO_ROOT / "cowork-api.sh"
    if script.is_file() and os.access(script, os.X_OK):
        try:
            pid = int(NATIVE_PID_FILE.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        if pid > 1 and pid in {os.getpid(), os.getppid()}:
            return pid
    return None


def _secret_entries() -> list[dict]:
    """The secret store's entries. Until the lifespan moves ``secrets.env``
    into ``secrets/``, the configured new home may not exist yet; the old file
    is read then, so the startup fingerprint matches the moved file's and the
    move alone never reports a restart."""
    new_home = secrets_dir() / "secrets.env"
    old = quirq_state_dir() / "secrets.env"
    configured = Path(agent_env.ENV_FILE)
    if configured == new_home and not configured.exists() and old.is_file():
        try:
            return agent_env.parse_env_file(old.read_text(encoding="utf-8"))
        except OSError:
            return []
    return load_env_entries()


def _secrets_fingerprint() -> str:
    """Hash the write-only secret store without retaining or returning values."""
    digest = hashlib.sha256()
    rows = sorted(
        (
            str(entry.get("key") or "").strip(),
            str(entry.get("value") or ""),
        )
        for entry in _secret_entries()
        if str(entry.get("key") or "").strip()
    )
    for key, value in rows:
        digest.update(key.encode("utf-8"))
        digest.update(b"\0")
        digest.update(value.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


_STARTUP_SECRETS_FINGERPRINT = _secrets_fingerprint()


def runtime_config_file() -> Path:
    configured = (os.getenv("QUIRQ_RUNTIME_FILE", "") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return settings_dir() / "runtime.env"


def root_config_file() -> Path:
    return settings_dir() / "roots.env"


def _parse_env_file(
    path: Path,
    allowed_keys: frozenset[str] = RUNTIME_CONFIG_KEYS,
) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key in allowed_keys:
            values[key] = value.strip()
    return values


def _as_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUE_VALUES


def _as_interval(value: str | None, *, default: float = 1.0) -> float:
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return min(60.0, max(0.25, parsed))


def _listen_port() -> int:
    try:
        return int(os.getenv("PORT", "5002") or "5002")
    except ValueError:
        return 5002


def effective_settings() -> dict[str, Any]:
    return {
        "agent_name": get_active_agent().name,
        "watcher_enabled": _as_bool(
            os.getenv("QUIRQ_WATCHER_ENABLED"),
            default=True,
        ),
        "watcher_interval_seconds": _as_interval(
            os.getenv("QUIRQ_WATCHER_INTERVAL_SECONDS")
        ),
        "watcher_source_mode": (
            "all"
            if (os.getenv("QUIRQ_WATCHER_SOURCE_MODE", "active") or "")
            .strip()
            .lower()
            == "all"
            else "active"
        ),
    }


def _is_exception(agent: str | None) -> bool:
    """Whether ``agent`` names an agent with its own gateway rather than a runtime."""
    return any(m.name == agent and m.boot_rank is None for m in all_agents())


def saved_settings() -> dict[str, Any] | None:
    values = _parse_env_file(runtime_config_file())
    if not values:
        return None
    saved_agent = values.get("AGENT_NAME")
    if not saved_agent:
        agent = get_active_agent().name
    elif _is_exception(saved_agent) or preferred_runtime() is None:
        agent = saved_agent
    else:
        agent = default_runtime()       # the Space setting outranks the saved seed
    return {
        "agent_name": agent,
        "watcher_enabled": _as_bool(
            values.get("QUIRQ_WATCHER_ENABLED"),
            default=True,
        ),
        "watcher_interval_seconds": _as_interval(
            values.get("QUIRQ_WATCHER_INTERVAL_SECONDS")
        ),
        "watcher_source_mode": (
            "all"
            if (
                values.get(
                    "QUIRQ_WATCHER_SOURCE_MODE",
                    os.getenv("QUIRQ_WATCHER_SOURCE_MODE", "active"),
                )
                or ""
            )
            .strip()
            .lower()
            == "all"
            else "active"
        ),
    }


def configured_settings() -> dict[str, Any]:
    return saved_settings() or effective_settings()


def _runtime_settings_restart_required() -> bool:
    saved = saved_settings()
    return saved is not None and saved != effective_settings()


def secrets_restart_required() -> bool:
    """Return whether the write-only store changed since process startup."""
    return _secrets_fingerprint() != _STARTUP_SECRETS_FINGERPRINT


def roots_restart_required() -> bool:
    """Whether saved storage roots differ from the ones now in use.

    Startup reads roots.env, so this is a restart condition like the other
    two — not an installer-only one.
    """
    return bool(root_settings()["change_required"])


def restart_reasons() -> list[str]:
    reasons: list[str] = []
    if _runtime_settings_restart_required():
        reasons.append("runtime")
    if secrets_restart_required():
        reasons.append("secrets")
    if roots_restart_required():
        reasons.append("roots")
    return reasons


def restart_required() -> bool:
    return bool(restart_reasons())


def validate_settings(payload: dict[str, Any]) -> dict[str, Any]:
    agent_name = str(payload.get("agent_name") or "").strip()
    available = {manifest.name for manifest in all_agents()}
    if agent_name not in available:
        raise ValueError(
            f"Unknown agent backend '{agent_name}'. Available: "
            + ", ".join(sorted(available))
        )

    watcher_enabled = payload.get("watcher_enabled")
    if not isinstance(watcher_enabled, bool):
        raise ValueError("watcher_enabled must be true or false")

    raw_interval = payload.get("watcher_interval_seconds")
    if isinstance(raw_interval, bool):
        raise ValueError("watcher_interval_seconds must be a number")
    try:
        interval = float(raw_interval)
    except (TypeError, ValueError) as exc:
        raise ValueError("watcher_interval_seconds must be a number") from exc
    if not 0.25 <= interval <= 60:
        raise ValueError("watcher_interval_seconds must be between 0.25 and 60")

    source_mode = str(payload.get("watcher_source_mode") or "").strip().lower()
    if source_mode not in {"active", "all"}:
        raise ValueError("watcher_source_mode must be 'active' or 'all'")

    return {
        "agent_name": agent_name,
        "watcher_enabled": watcher_enabled,
        "watcher_interval_seconds": interval,
        "watcher_source_mode": source_mode,
    }


def _write_private_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
        text=True,
    )
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        path.chmod(0o600)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise


async def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Save the Setup tab: a newly chosen runtime becomes the Space setting; the rest goes to ``runtime.env``."""
    clean = validate_settings(payload)
    agent = clean["agent_name"]
    # AGENT_NAME is written, as before, unless the Space setting took a new
    # choice: then the saved seed stays. Leaving the current runtime unchanged
    # records nothing, so the boot order keeps applying until someone chooses.
    took = (agent in {m.name for m in runtimes()} and not _is_exception(get_active_agent().name)
            and not (agent == default_runtime() and preferred_runtime() is None)
            and await _set_space_default(agent))
    agent_line = _parse_env_file(runtime_config_file()).get("AGENT_NAME") if took else agent
    interval = f"{clean['watcher_interval_seconds']:g}"
    text = (
        "# Managed by Quirq Runtime Setup. Non-secret settings only.\n"
        + (f"AGENT_NAME={agent_line}\n" if agent_line else "")
        + f"QUIRQ_WATCHER_ENABLED={'true' if clean['watcher_enabled'] else 'false'}\n"
        f"QUIRQ_WATCHER_INTERVAL_SECONDS={interval}\n"
        f"QUIRQ_WATCHER_SOURCE_MODE={clean['watcher_source_mode']}\n"
    )
    await asyncio.to_thread(_write_private_text, runtime_config_file(), text)
    return clean


async def _set_space_default(agent: str) -> bool:
    """Make ``agent`` the Space's preferred runtime; False when storm can't take it now."""
    from services.cowork_agent.storm import engine as storm_engine, runtime_policy

    try:
        await runtime_policy.set_default(storm_engine.current(), agent, storm_engine.runtime_providers())
    except ServiceError as exc:
        print(f"⚠️ runtime-config: the Space setting wasn't saved ({exc.code}); AGENT_NAME is, for a restart")
        return False
    return True


def _validate_host_root(value: Any, *, label: str) -> str:
    path = str(value or "").strip()
    if not path:
        raise ValueError(f"{label} is required")
    if "\n" in path or "\r" in path or "\0" in path:
        raise ValueError(f"{label} contains unsupported characters")
    if not Path(path).is_absolute():
        raise ValueError(f"{label} must be an absolute host path")
    normalized = os.path.normpath(path)
    if normalized == os.path.sep:
        raise ValueError(f"{label} cannot be the filesystem root")
    return normalized


def validate_root_settings(payload: dict[str, Any]) -> dict[str, str]:
    projects_root = _validate_host_root(
        payload.get("xo_projects_root"),
        label="XO root",
    )
    state_root = _validate_host_root(
        payload.get("quirq_state_root"),
        label="Quirq root",
    )
    try:
        common = os.path.commonpath([projects_root, state_root])
    except ValueError as exc:
        raise ValueError("XO root and Quirq root must be on compatible paths") from exc
    if common == state_root:
        raise ValueError(
            "XO root and Quirq root must be separate, non-nested directories"
        )
    if common == projects_root:
        # Mirror install.sh's validate_separate_roots: the one allowed nesting
        # is the state root as a hidden directory directly inside the projects
        # root — the default ./ and ./.quirq layout the installer itself
        # creates. quirq_catalog skips dot-prefixed entries when enumerating
        # projects, so ".quirq" there can never be mistaken for one. Anything
        # deeper, not hidden, or equal stays forbidden.
        relative = os.path.relpath(state_root, projects_root)
        if (
            relative == os.curdir
            or os.sep in relative
            or not relative.startswith(".")
        ):
            raise ValueError(
                "XO root and Quirq root must be separate, non-nested directories"
            )
    return {
        "xo_projects_root": projects_root,
        "quirq_state_root": state_root,
    }


def save_root_settings(payload: dict[str, Any]) -> dict[str, str]:
    clean = validate_root_settings(payload)
    text = (
        "# Managed by Quirq Runtime Setup. Read at server startup;\n"
        "# an exported shell/container value still wins over these.\n"
        f"XO_PROJECTS_ROOT={clean['xo_projects_root']}\n"
        f"QUIRQ_STATE_ROOT={clean['quirq_state_root']}\n"
    )
    _write_private_text(root_config_file(), text)
    return clean


def _same_root(left: str, right: str) -> bool:
    """Whether two root strings name the same directory.

    ``xo_projects_root()`` resolves symlinks; the Setup tab saves the path
    the user typed. Comparing the strings alone would leave an install whose
    home is a symlink permanently stuck on "restart required".
    """
    if left == right:
        return True
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except OSError:
        return False


def applied_roots() -> dict[str, str]:
    """The roots this process is actually using.

    Resolved through the same helpers every tab reads from
    (``xo_projects_root`` / ``quirq_state_dir``) so Setup can never report a
    root the rest of the app is not using.

    QUIRQ_HOST_* are the Docker installer's container→host translations and
    win when set. Native runs never set them, so fall back to the real roots
    — otherwise Setup shows empty fields and "not reported" for an install
    that is running fine.
    """
    return {
        "xo_projects_root": (
            (os.getenv("QUIRQ_HOST_PROJECTS_ROOT", "") or "").strip()
            or str(xo_projects_root())
        ),
        "quirq_state_root": (
            (os.getenv("QUIRQ_HOST_STATE_ROOT", "") or "").strip()
            or str(quirq_state_dir())
        ),
    }


def _root_apply_command() -> str:
    """The command Setup shows to make saved roots take effect.

    Two audiences, two commands:

    * Installer-managed container: the website one-liner. Re-running it also
      remaps the bind mounts, which only the installer can do — a plain
      restart cannot.
    * Native install: re-run the checkout's own ``install.sh`` (it re-reads
      ``roots.env`` and restarts). Shown with its real absolute path so it is
      copy-paste ready, instead of a remote ``curl`` the local user does not
      need — they already have the repo the server is running from.

    Falls back to the website one-liner if that script is not on disk, so a
    checkout without ``install.sh`` never shows a broken command.
    """
    if _as_bool(os.getenv("QUIRQ_MANAGED_CONTAINER"), default=False):
        return INSTALL_COMMAND
    script = Path(__file__).resolve().parents[2] / "install.sh"
    if not script.is_file():
        return INSTALL_COMMAND
    return f'cd "{script.parent}" && ./install.sh'


def root_settings() -> dict[str, Any]:
    current = applied_roots()
    saved = _parse_env_file(root_config_file(), ROOT_CONFIG_KEYS)
    configured = {
        "xo_projects_root": saved.get(
            "XO_PROJECTS_ROOT",
            current["xo_projects_root"],
        ),
        "quirq_state_root": saved.get(
            "QUIRQ_STATE_ROOT",
            current["quirq_state_root"],
        ),
    }
    change_required = not all(
        _same_root(configured[key], current[key]) for key in current
    )
    return {
        "applied": current,
        "configured": configured,
        "change_required": change_required,
        # Saved roots are read at startup (server.py), so a plain restart
        # applies them. The apply command is native-vs-container aware: the
        # local checkout's install.sh for native runs, the website one-liner
        # for containers (where it also remaps the bind mounts).
        "applied_on_restart": True,
        "apply_command": _root_apply_command(),
        "config_file": str(root_config_file()),
    }


def _path_status(container_path: Path, host_path: str = "") -> dict[str, Any]:
    exists = container_path.exists()
    return {
        "container_path": str(container_path),
        "host_path": host_path,
        "exists": exists,
        "readable": exists and os.access(container_path, os.R_OK),
        "writable": exists and os.access(container_path, os.W_OK),
    }


def _count_session_files(home_dir: Path, patterns: list[str]) -> tuple[int, str | None]:
    count = 0
    latest_path: Path | None = None
    latest_mtime = -1.0
    for pattern in patterns:
        try:
            matches = home_dir.glob(pattern)
        except (OSError, ValueError):
            continue
        for path in matches:
            if not path.is_file():
                continue
            count += 1
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = -1.0
            if mtime > latest_mtime:
                latest_mtime = mtime
                latest_path = path
            if count >= _SESSION_SCAN_CAP:
                return count, str(latest_path) if latest_path else None
    return count, str(latest_path) if latest_path else None


def _declared_secrets(manifest: Any) -> list[dict[str, str]]:
    setup = manifest.raw.get("runtime_setup") or {}
    rows = setup.get("secrets") or []
    out: list[dict[str, str]] = []
    for row in rows:
        if isinstance(row, str):
            out.append({"key": row, "label": row, "description": ""})
            continue
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "").strip()
        if not key:
            continue
        out.append(
            {
                "key": key,
                "label": str(row.get("label") or key),
                "description": str(row.get("description") or ""),
            }
        )
    return out


def _installable(manifest) -> bool:
    """A runtime with a lifecycle installs through its ``install`` job; a gateway agent through its setup.sh."""
    lifecycle = manifest.raw.get("lifecycle")
    if lifecycle is not None:
        return bool(lifecycle.get("install"))
    return (REPO_ROOT / "config" / "agents" / manifest.name / "setup.sh").is_file()


def runtime_sources() -> list[dict[str, Any]]:
    applied_agent = get_active_agent().name
    source_mode = effective_settings()["watcher_source_mode"]
    host_home = (os.getenv("QUIRQ_HOST_HOME", "") or "").rstrip("/")
    configured_keys = {
        str(entry.get("key") or "")
        for entry in load_env_entries()
        if str(entry.get("value") or "").strip()
    }
    sources: list[dict[str, Any]] = []
    for manifest in sorted(all_agents(), key=lambda item: item.name):
        setup = manifest.raw.get("runtime_setup") or {}
        patterns = [
            str(pattern)
            for pattern in setup.get("session_globs") or []
            if isinstance(pattern, str) and pattern
        ]
        session_files, latest_session_file = _count_session_files(
            manifest.home_dir,
            patterns,
        )
        try:
            relative_home = manifest.home_dir.relative_to(Path.home())
            host_dir = str(Path(host_home) / relative_home) if host_home else ""
        except ValueError:
            host_dir = ""
        secret_rows = _declared_secrets(manifest)
        sources.append(
            {
                "name": manifest.name,
                "active": manifest.name == applied_agent,
                "watched": source_mode == "all" or manifest.name == applied_agent,
                "binary": manifest.binary,
                # A gateway-only runtime has no local executable to install.
                "binary_available": cli_installed(manifest) if manifest.binary else None,
                "bootstrap_available": _installable(manifest),
                # Where to get the runtime, from its own manifest (core never
                # knows an agent's URL). Absent → no link, nothing else changes.
                "install_url": str(manifest.raw.get("install_url") or "").strip() or None,
                "home": _path_status(manifest.home_dir, host_dir),
                "session_files": session_files,
                "latest_session_file": latest_session_file,
                "secrets": [
                    {**row, "configured": row["key"] in configured_keys}
                    for row in secret_rows
                ],
            }
        )
    return sources


async def runtime_status() -> dict[str, Any]:
    # Filesystem diagnostics stay off the event loop; only the applied,
    # binary-less agent needs a live check. Inactive runtimes are not probed.
    status = await asyncio.to_thread(_runtime_status)
    for source in status["agents"]:
        if not source["active"] or source["binary_available"] is not None:
            continue
        from services.cowork_agent.engine.dispatcher import AgentDispatcher

        try:
            async with asyncio.timeout(_AGENT_HEALTH_TIMEOUT_SECONDS):
                health = await AgentDispatcher(source["name"]).health()
            ok = health.get("ok") if isinstance(health, dict) else None
            source["health_ok"] = ok if isinstance(ok, bool) else None
        except Exception:
            # Setup must remain usable when the runtime is down. Do not expose
            # arbitrary adapter diagnostics or exception text (possibly secrets).
            source["health_ok"] = False
    return status


def _runtime_status() -> dict[str, Any]:
    # One resolution for the whole app: the same helper the Files, Graph,
    # Timeline, Chat and Quirq data paths call.
    projects_root = xo_projects_root()
    state_root = quirq_state_dir()
    configured = configured_settings()
    applied = effective_settings()
    reasons = restart_reasons()
    mode = restart_mode()
    # Additive and best-effort: the Setup card renders it when present, and
    # a failure here must not take down the whole runtime-config endpoint.
    try:
        from services.usage_sync import usage_reporting_status

        usage_reporting: dict[str, Any] | None = usage_reporting_status()
    except Exception:
        usage_reporting = None
    return {
        "usage_reporting": usage_reporting,
        "configured": configured,
        "applied": applied,
        "restart_required": bool(reasons),
        "restart_reasons": reasons,
        "restart_supported": mode != "foreground",
        "restart_mode": mode,
        "managed_container": _as_bool(
            os.getenv("QUIRQ_MANAGED_CONTAINER"),
            default=False,
        ),
        "network": {
            "listen_port": _listen_port(),
            "public_url": (
                os.getenv("QUIRQ_PUBLIC_URL", "") or ""
            ).strip(),
        },
        "roots": root_settings(),
        "agents": runtime_sources(),
        "paths": {
            "projects": _path_status(
                projects_root,
                (os.getenv("QUIRQ_HOST_PROJECTS_ROOT", "") or "").strip(),
            ),
            "ai_workspace": _path_status(
                Path(
                    (os.getenv("AI_WORKSPACE_ROOT", "") or "").strip()
                    or projects_root
                ).expanduser()
            ),
            "state": _path_status(
                state_root,
                (os.getenv("QUIRQ_HOST_STATE_ROOT", "") or "").strip(),
            ),
            "runtime_file": _path_status(runtime_config_file()),
            "secrets_file": _path_status(
                Path(
                    (os.getenv("QUIRQ_SECRETS_FILE", "") or "").strip()
                    or secrets_dir() / "secrets.env"
                )
            ),
        },
    }
