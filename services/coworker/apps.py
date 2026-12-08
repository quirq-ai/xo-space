"""Registered existing apps and project sources for Coworker's Artifacts page.

The registry belongs to this installation, outside project autosync. Listing
never starts apps, probes URLs, creates projects, or records agent-made work.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from services.cowork_agent import project_layout
from services.storage.paths import quirq_state_dir

REGISTRY_NAME = "artifacts-apps.json"
MAX_BYTES = 1024 * 1024
MAX_APPS = 200
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= limit and not any(ord(c) < 32 or ord(c) == 127 for c in text) else None


def _url(value: Any) -> str | None:
    text = _text(value, 2048)
    if text is None or "\\" in text or any(c.isspace() for c in text):
        return None
    try:
        parsed = urlsplit(text)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            return None
        parsed.port                 # Reject malformed or out-of-range ports.
    except ValueError:
        return None
    return text


def _directory(value: Any) -> Path | None:
    text = _text(value, 4096)
    if text is None:
        return None
    try:
        path = Path(text)
        return path.resolve() if path.is_absolute() and path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _source_entry(folder: Path, value: Any) -> str | None:
    text = _text(value, 4096)
    if text is None or "\\" in text:
        return None
    try:
        relative = Path(text)
        if relative.is_absolute() or any(part.startswith(".") for part in relative.parts):
            return None
        candidate = (folder / relative).resolve()
        if candidate.is_relative_to(folder) and candidate.is_file():
            return relative.as_posix()
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def listing() -> list[dict[str, Any]]:
    """Only registered, existing direct projects of the active workspace.

    Optional ``source_checkout`` is existing-directory provenance, never an
    address accepted by a file-serving endpoint. ``source_entry`` is scoped to
    the cloned project. Availability describes registration, not live health.
    """
    try:
        registry = quirq_state_dir() / "settings" / REGISTRY_NAME
        with registry.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return []
        document = json.loads(data)
        entries = document.get("apps") if isinstance(document, dict) else None
        if not isinstance(entries, list):
            return []
        root = project_layout.xo_projects_root().resolve()
    except (OSError, RuntimeError, ValueError):
        return []
    apps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries[:MAX_APPS]:
        if not isinstance(entry, dict) or _directory(entry.get("workspace_root")) != root:
            continue
        project = _text(entry.get("project"), 255)
        if (project is None or project.startswith(".") or "/" in project or "\\" in project
                or Path(project).name != project):
            continue
        folder = _directory(str(root / project))
        if folder is None or folder.parent != root:
            continue
        id_ = _text(entry.get("id", project), 96)
        title = _text(entry.get("title"), 160)
        description = _text(entry.get("description", ""), 1200) or ""
        repo_url = _url(entry.get("repo_url"))
        if id_ is None or not _ID.fullmatch(id_) or id_ in seen or title is None or repo_url is None:
            continue
        app_url = _url(entry.get("app_url"))
        source = _directory(entry.get("source_checkout"))
        apps.append({"id": id_, "project": project, "title": title, "description": description,
                     "repo_url": repo_url, "app_url": app_url,
                     "source_checkout": str(source) if source else None,
                     "source_entry": _source_entry(folder, entry.get("source_entry")),
                     "availability": "registered" if app_url else "source",
                     "kind": "app" if app_url else "source"})
        seen.add(id_)
    return apps
