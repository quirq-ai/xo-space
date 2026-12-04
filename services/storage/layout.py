"""The folders of the machine-local state root (``~/.quirq/``).

::

    ~/.quirq/
    ├── projects/      one folder per project, named by pid; files/ holds the
    │                  person's edit log and the versions it kept
    ├── inbox/         the Inbox; activity/ holds the command log
    ├── agents/        the Space's agents, one <name>.md each (every project sees them)
    ├── skills/        where installed skills came from (sources.json); previews/
    │                  holds GitHub previews, deleted after 15 minutes
    ├── connections/   one folder per connection
    ├── scheduler/     saved commands and their run history
    ├── sharing/       shared repos this machine has already seen
    ├── usage/         how far usage has been reported to XO
    ├── settings/      Space-wide choices
    ├── secrets/       credentials (and ui-writer.key, the UI proxy's save key)
    ├── engine/        storm's store (xo.db): sessions, turns, chats, review;
    │                  turns/ holds each turn's raw CLI output
    ├── upkeep/        what the storage upkeep did, and its working files
    ├── run/           live processes' folders and the engine lock; nothing to keep
    ├── cache/         safe to delete: rebuilt automatically
    ├── logs/          safe to delete
    ├── quarantine/    moved aside by a person; delete by hand
    └── .locks/        internal

Each folder is named here once, and every store asks for it through these
functions. A new store goes under the Space UI section and page that shows it
(``<section>/<page>/``, e.g. ``inbox/activity/``); the older folders above keep
their names until the layout as a whole follows the UI.
How an older install's files get here is :mod:`services.storage.migrations`.
"""

from __future__ import annotations

import logging
from pathlib import Path

from services.storage.paths import quirq_state_dir
from utils.runtime_env import inbox_activity_dir, logs_dir, scheduler_dir  # noqa: F401  (defined below the services layer)

logger = logging.getLogger(__name__)


def projects_dir() -> Path:
    return quirq_state_dir() / "projects"


def sessions_dir() -> Path:
    """``~/.quirq/sessions/``: the index of sessions started with no project
    (they run in the projects root). Per-project indexes live under
    ``projects/<key>/sessions/``; this is the Space's own, one level up, so no
    project key can ever collide with it."""
    return quirq_state_dir() / "sessions"


def inbox_dir() -> Path:
    return quirq_state_dir() / "inbox"


def agents_dir() -> Path:
    """``~/.quirq/agents/``: the Space's agents, ``<name>.md`` in Claude
    Code's agent shape. A project's ``.xo/agents/<name>.md`` replaces the
    one here with the same name. Edited through the project-files code under
    its reserved id (``services.project_files.address.SPACE_ID``)."""
    return quirq_state_dir() / "agents"


def skills_dir() -> Path:
    """``~/.quirq/skills/``: ``sources.json`` (the repo and commit each skill
    installed from GitHub came from) and ``previews/`` (a GitHub repo's
    shallow clone between preview and install). Never the skills themselves:
    those live where the runtimes load them."""
    return quirq_state_dir() / "skills"


def connections_dir() -> Path:
    return quirq_state_dir() / "connections"


def sharing_dir() -> Path:
    return quirq_state_dir() / "sharing"


def usage_dir() -> Path:
    return quirq_state_dir() / "usage"


def settings_dir() -> Path:
    return quirq_state_dir() / "settings"


def secrets_dir() -> Path:
    return quirq_state_dir() / "secrets"


def engine_dir() -> Path:
    """``~/.quirq/engine/``: storm's store, ``xo.db`` (with its ``-wal`` and
    ``-shm``), and its raw turn logs (``turn_logs_dir``)."""
    return quirq_state_dir() / "engine"


def turn_logs_dir() -> Path:
    """``~/.quirq/engine/turns/``: each turn's raw CLI output,
    ``<turn id>.jsonl`` (folder 0700, files 0600), packed to ``.jsonl.gz`` 14
    days after its last write (``services.upkeep``); never deleted."""
    return engine_dir() / "turns"


def run_dir() -> Path:
    """``~/.quirq/run/``: the engine lock and each live session's own folder
    (0700). Only what a running server needs; boot recovery clears it."""
    return quirq_state_dir() / "run"


def cache_dir() -> Path:
    return quirq_state_dir() / "cache"


def locks_dir() -> Path:
    return quirq_state_dir() / ".locks"


def quarantine_dir() -> Path:
    """Data a person moved aside instead of deleting. Nothing reads it; a
    person empties it by hand."""
    return quirq_state_dir() / "quarantine"


def ensure_parent_dir(path: Path) -> None:
    """Create ``path``'s folder. The credentials folder is kept owner-only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent == secrets_dir():
        try:
            path.parent.chmod(0o700)
        except OSError:
            logger.warning("layout: could not make %s owner-only", path.parent)
