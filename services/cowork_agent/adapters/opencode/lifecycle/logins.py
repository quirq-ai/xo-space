"""OpenCode's saved logins, read from its own database without ever selecting the credential value."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from services.cowork_agent.adapters.kept_check import stamp as kept_stamp


@dataclass(frozen=True)
class Login:
    id: str
    integration: str
    method: str
    label: str


def db_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(data_home).expanduser() / "opencode" / "opencode.db"


def read_only_uri(path: Path) -> str:
    # as_uri percent-encodes ? and #, which would otherwise end the path
    return Path(path).absolute().as_uri() + "?mode=ro"


def stamp(path: Path) -> tuple:
    # what moves when OpenCode writes its database: the file, and its -wal, which takes new rows first
    return kept_stamp([path, f"{path}-wal"])


_kept: tuple[tuple, list[Login]] | None = None


def active_logins(path: Path | None = None) -> list[Login]:
    # read again only when the database moved: one state read asks for the logins more than once
    global _kept
    path = path or db_path()
    key = (str(path), stamp(path))
    kept = _kept
    if kept is None or kept[0] != key:
        found = _read(path)
        if found is None:
            return []       # a failed read (a busy database) is tried again next time, not kept
        kept = _kept = key, found
    return list(kept[1])


def read_active(path: Path | None = None) -> list[Login] | None:
    # the active logins as the database holds them now; None while it can't be read (never "no login")
    path = path or db_path()
    return _read(path) if path.exists() else []


def saved_logins(path: Path | None = None) -> list[Login]:
    # every saved login, active or not: signing out removes them all, so OpenCode can't fall back to another
    return _read(path or db_path(), active_only=False) or []


def _read(path: Path, *, active_only: bool = True) -> list[Login] | None:
    uri = read_only_uri(path)
    query = "SELECT id, integration_id, method_id, label FROM credential" + (" WHERE active = 1" if active_only else "")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=0.2)
        try:
            rows = db.execute(query)
            return [Login(*row) for row in rows.fetchall()]
        finally:
            db.close()
    except sqlite3.Error:
        return None
