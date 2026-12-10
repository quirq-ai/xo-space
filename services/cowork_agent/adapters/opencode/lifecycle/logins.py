"""OpenCode's saved logins, read from its own database without ever selecting the credential value."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path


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


def active_logins(path: Path | None = None) -> list[Login]:
    uri = read_only_uri(path or db_path())
    try:
        db = sqlite3.connect(uri, uri=True, timeout=0.2)
        try:
            rows = db.execute("SELECT id, integration_id, method_id, label FROM credential WHERE active = 1")
            return [Login(*row) for row in rows.fetchall()]
        finally:
            db.close()
    except sqlite3.Error:
        return []
