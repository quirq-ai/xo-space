"""The usage service: every runtime's usage, read once into telemetry.db, for every view.

How it runs is defined here; where a runtime's usage lives and how it counts is
defined in that runtime's ``adapters/<name>/usage/`` (see :mod:`.runtimes`), so a
runtime whose format changes is fixed in its adapter alone.

    from services import telemetry
    telemetry.usage().summary_card(window={"days": 30})        # every runtime
    telemetry.usage(keep={("codex", "<id>")}).analytics(...)   # some sessions (a project's)
    telemetry.usage(only="codex").list_sessions()              # one runtime's
    telemetry.sessions()                                       # the Sessions view's providers

The first reader waits for initial ingestion. The background collector keeps
the store current after that, independently of how often consumers poll.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Optional

from .combine import Usage
from .ingest import Reader
from services.advisory.live import LiveUsage
from types import ModuleType
from .runtimes import Runtime, runtime, runtimes
from .sessions_view import contribution
from .store import Store
from .query import Totals

logger = logging.getLogger(__name__)

INTERVAL_S = 30.0           # the background loop's pace

_lock = threading.Lock()
_service: Optional["Service"] = None


def live() -> LiveUsage:
    """In-memory account and turn readings, independent of historical refreshes."""
    from services.advisory import current
    return current().live_usage


def failed_files() -> tuple[tuple[str, str], ...]:
    """Files skipped in the latest completed collection, without triggering a scan."""
    from services.cowork_agent.visualizer.watcher import failed_usage_files
    files = _service.reader.failed_files if _service is not None else ()
    return tuple(sorted(set(files).union(failed_usage_files())))


def db_path():
    from services.storage.layout import usage_dir
    return usage_dir() / "telemetry.db"


class Service:
    def __init__(self, path) -> None:
        self._path = path
        self.store = Store(path)
        self.reader = Reader(self.store)
        self._ready = threading.Event()
        self._refreshing = threading.Lock()
        self._imported = False
        self._project_index: tuple[dict[tuple[str, str], str], dict[str, dict[tuple[str, str], str]]] | None = None

    def refresh(self, *, initial_only: bool = False) -> int:
        """Share cold-start ingestion and leave subsequent refreshes to the collector."""
        if initial_only and self._ready.is_set():
            return 0
        with self._refreshing:
            if initial_only and self._ready.is_set():
                return 0
            try:
                return self._collect()
            except sqlite3.DatabaseError as exc:
                if not Store.is_corrupt(exc):
                    raise
                self._ready.clear()
                replacement = Store(self._path)
                self.store = replacement
                self.reader = Reader(replacement)
                self._imported = False
                return self._collect()

    def _collect(self):
        from .pricing import reload_rates
        self.store.refresh_totals()
        checked = self.store.get_meta("totals_checked") or ""
        if not checked.startswith(datetime.now(timezone.utc).date().isoformat()):
            self.store.check_totals()
        off = disabled()
        providers = runtimes(refresh=True)
        reload_rates()
        changed = self.reader.refresh(r for r in providers if r.name not in off)
        for provider in providers:
            if provider.served and provider.name not in off:
                self.store.price_missing(provider)
        if not self._imported:
            from .argus_import import import_once
            import_once(self.store)
            self._imported = self.store.get_meta("argus_import") is not None
        if self._project_index is not None:
            self._rebuild_projects()
        self._ready.set()
        return changed

    def _read_projects(self) -> dict[tuple[str, str], str]:
        from services.cowork_agent.visualizer.project_index import project_id_for_cwd

        placed: dict[str, Optional[str]] = {}
        result = {}
        for name, native, folder in self.store.reader().execute(
                "select runtime,native,project from sessions where parent is null and project<>''"):
            if folder not in placed:
                placed[folder] = project_id_for_cwd(folder)
            if placed[folder] is not None:
                result[name, native] = placed[folder]
        return result

    def _rebuild_projects(self) -> None:
        """Replace both indexes while the caller holds _refreshing."""
        projects = self._read_projects()
        groups = {}
        for key, project in projects.items():
            groups.setdefault(project, {})[key] = project
        self._project_index = (projects, groups)

    def projects(self, project_id: Optional[str] = None) -> dict[tuple[str, str], str]:
        self.refresh(initial_only=True)
        index = self._project_index
        if index is None:
            with self._refreshing:
                if self._project_index is None:
                    self._rebuild_projects()
                index = self._project_index
        projects, groups = index
        return (projects if project_id is None else groups.get(project_id, {})).copy()

    def sync_payload(self, *, since_date: Optional[str] = None, repair_pending: bool = False) -> dict:
        """Hold the collection boundary while making the daily export."""
        self.refresh(initial_only=True)
        with self._refreshing:
            from . import pricing
            incomplete = sorted(self.reader.incomplete)
            if pricing.error:
                incomplete.append("model pricing")
            # A recovered input can contain dates older than either watermark.
            # Replay once collection is healthy, including after a process restart.
            since = None if repair_pending and not incomplete else since_date
            result = Usage(self.store, runtimes()).sync_payload(since_date=since)
            if incomplete:
                result["__incomplete__"] = incomplete
            return result


def disabled() -> set[str]:
    """Runtimes whose collection is switched off on the Configure page: never read."""
    from services.telemetry_sources import disabled_source_ids
    return disabled_source_ids()


def service() -> Service:
    global _service
    with _lock:
        if _service is None:
            _service = Service(db_path())
        return _service


def usage(keep: Optional[set] = None, *, only: Optional[str] = None, narrow: bool = False) -> Usage:
    """Every runtime's usage views as one (``keep``: only these ``(runtime, session id)``;
    ``only``: that runtime's alone). Raises LookupError for an ``only`` with no usage module."""
    chosen = runtimes()
    if only is not None:
        chosen = [r for r in chosen if r.name == only]
        if not chosen:
            raise LookupError(f"{only} has no usage module")
    s = service()
    if any(r.served for r in chosen):
        s.refresh(initial_only=True)
    return Usage(s.store, chosen, keep, narrow=narrow)


def runtime_views(name: str, *, session_id: Optional[str] = None) -> Totals | ModuleType:
    """The named runtime's own wire contract, including native passthrough views."""
    provider = runtime(name)
    if provider is None:
        raise LookupError(f"{name} has no usage module")
    if not provider.served:
        return provider.module
    s = service()
    s.refresh(initial_only=True)
    return Totals(s.store, [provider], only=session_id)


def project_sessions(project_id: Optional[str] = None) -> dict[tuple[str, str], str]:
    """``(runtime, session id) → project id`` for one project's sessions (None: every
    project's). A session belongs to the project its working folder is in, the watcher's
    rule, so a chat run straight in a CLI counts too."""
    return service().projects(project_id)


def sessions() -> list[tuple[Runtime, Optional[dict], Optional[str]]]:
    """``(runtime, contribution, error)`` for every runtime the service reads, for the
    Sessions view; a switched-off runtime has neither (it is not read)."""
    s = service()
    s.refresh(initial_only=True)
    off = disabled()
    out = []
    for rt in runtimes():
        if not rt.served:
            continue
        if rt.name in off:
            out.append((rt, None, None))
            continue
        try:
            answer = contribution(s.store, rt)
            out.append((rt, answer, None))
        except Exception as exc:  # noqa: BLE001 - one runtime's failure is shown, not fatal
            out.append((rt, None, f"{type(exc).__name__}: {exc}"))
    return out


async def run() -> None:
    """Keep telemetry.db current in the background (cancel the task to stop)."""
    from services.periodic import run_forever

    async def tick() -> None:
        await asyncio.to_thread(service().refresh)

    await run_forever("usage", tick, interval_s=lambda: float(os.getenv("XO_USAGE_INTERVAL_S") or INTERVAL_S),
                      logger=logger)


__all__ = ["Service", "Usage", "Runtime", "runtime", "runtimes", "runtime_views", "service", "usage", "live", "project_sessions", "sessions", "run", "db_path"]
