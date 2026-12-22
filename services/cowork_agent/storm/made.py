"""What a chat's threads handed the owner on purpose, one ``made`` row each.

An artifact is what a thread deliberately produced for the owner: a file or
link it shared (``share_files``) or listed as its result (``submit_result``),
and the address of an app once it is deployed (``record_deploy``).
Nothing is inferred from what a tool wrote or a reply mentioned, and code is
never an artifact (``is_code``): not a source or config file, not a commit or
a branch. Rows from before that rule (``write``, ``reply``, ``branch``) are
kept but not listed."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from services.cowork_agent import project_layout
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine import Engine, Writes
from services.cowork_agent.storm.engine.ports import iso as clock_iso
from services.cowork_agent.storm.store import StoredEvent
from services.cowork_agent.storm.worktrees import trees
from services.errors import ServiceError
from services.storage.atomic_write import create_file_exclusive
from services.timestamps import iso, parse_ts
from services.xo_structure import WORKTREES_DIRNAME, XO_DIRNAME, XO_GITIGNORE

log = logging.getLogger(__name__)

#: Under a project's ``.xo/``: the copies of what removed worktrees shared.
MADE_DIRNAME = "made"
GITIGNORE_TEXT = "# XO Space: copies of what threads shared, kept out of git\n*\n"
#: The tool kinds whose successful calls wrote a file (for ``after_turn``).
WRITE_KINDS = ("create_file", "edit_file")
#: The sources a person's list shows: what a thread handed over on purpose.
LISTED_SOURCES = ("share", "result", "deploy")
#: A gone file (``gone_at``) leaves the list this long after, unless pinned.
GONE_KEPT_DAYS = 30
#: Code, by file name: never an artifact, even shared or submitted. HTML is a
#: page, and Markdown, PDF, images and data are documents, not code.
CODE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".swift", ".rb",
    ".php", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".sh", ".bash", ".zsh", ".ps1", ".lua", ".sql", ".css",
    ".scss", ".sass", ".less", ".vue", ".svelte", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".lock",
    ".env"})
CODE_NAMES = frozenset({"dockerfile", "makefile", "containerfile", "justfile", "procfile", "gemfile",
                        "rakefile", "package.json", "package-lock.json", "tsconfig.json", "pyproject.toml"})
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"})
#: A file larger than this isn't copied when its worktree goes.
COPY_MAX_BYTES = 50 * 1024 * 1024
#: Path segments whose files are never Made: git's, XO's own records, and
#: what a build or install recreates.
SKIPPED_SEGMENTS = frozenset({".git", "node_modules", "__pycache__", ".venv", ".pytest_cache"})
#: The links one summary yields at most (the old-records backfill).
MAX_LINKS = 20
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
EVENT = "made"
_MD_LINK = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^\s)]+)\)")
_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_TRAILING = ".,;:!?*_~'\""
_COLUMNS = ("id, seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, bytes, "
            "copy_path, created_at, updated_at, pinned_at, gone_at")

_running: "Made | None" = None


class MadeRefused(ServiceError):
    pass


def current() -> "Made":
    if _running is None:
        raise MadeRefused("made_unavailable", "Made isn't running in this server yet; retry shortly.", status=503)
    return _running


def item_id(chat_id: str, key_kind: str, key: str) -> str:
    return "made_" + hashlib.sha256(f"{chat_id}\0{key_kind}\0{key}".encode("utf-8")).hexdigest()[:16]


def shared_path(folder: str | Path, path: str) -> Path:
    """Where a shared file is: its ``share`` event's ``folder`` and ``path``."""
    return Path(os.path.normpath(Path(folder) / path))


def file_id(chat_id: str, path: str | Path) -> str:
    """The Made item of a file at ``path`` (absolute, normalized)."""
    return item_id(chat_id, "file", str(path))


def link_id(chat_id: str, url: str) -> str:
    """The Made item of a link."""
    return item_id(chat_id, "link", url)


def is_code(name: str) -> bool:
    """Whether a file is code by its name: never an artifact."""
    lower = name.lower()
    return lower in CODE_NAMES or any(lower.endswith(suffix) for suffix in CODE_SUFFIXES)


def _file_kind(name: str, mime: str | None) -> tuple[str, str]:
    mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return ("image" if mime.startswith("image/") else "file"), mime


def _skipped(path: Path) -> bool:
    parts = path.parts
    if SKIPPED_SEGMENTS.intersection(parts):
        return True
    # XO's own records under .xo/ are never Made; a thread worktree's files are.
    for i, part in enumerate(parts[:-1]):
        if part == XO_DIRNAME and not (i + 1 < len(parts) and parts[i + 1] == WORKTREES_DIRNAME):
            return True
    return False


def links(text: str) -> list[tuple[str, str]]:
    """``(url, name)`` of each http(s) link in ``text``, once each, in order:
    a Markdown link's text is its name, a bare URL is its own."""
    found: dict[str, str] = {}
    for name, url in _MD_LINK.findall(text):
        found.setdefault(url.rstrip(_TRAILING), name.strip())
    for url in _URL.findall(text):
        url = url.rstrip(_TRAILING)
        found.setdefault(url, url)
    return list(found.items())[:MAX_LINKS]


class Made:
    def __init__(self) -> None:
        self.engine: Engine | None = None
        self._tasks: set[asyncio.Task] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        #: Called at each turn's end with ``(turn.finished event, [(path,
        #: tool kind)], reply message id)`` for the files its tools wrote.
        self.after_turn: list[Callable[[StoredEvent, list[tuple[Path, str]], str | None], Awaitable[None]]] = []

    # ── life ─────────────────────────────────────────────────────────────

    def start(self, engine: Engine) -> None:
        global _running
        self.engine = engine
        engine.subscribe(self)
        _running = self
        self._spawn("", self._backfill())

    async def stop(self) -> None:
        global _running
        if _running is self:
            _running = None
        if self.engine is not None:
            self.engine.unsubscribe(self)
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # ── hearing the engine ───────────────────────────────────────────────

    def committed(self, events: Sequence[StoredEvent]) -> None:
        for event in events:
            if not event.chat_id:
                continue
            if event.type == "share":
                self._spawn(event.chat_id, self._shared(event))
            elif event.type == "turn.finished" and event.turn_id and event.session_id:
                self._spawn(event.chat_id, self._turn_wrote(event))

    def ephemeral(self, event: c.Event, epoch: int) -> None:
        """Nothing live matters here."""

    async def _shared(self, event: StoredEvent) -> None:
        folder = Path(event.data.get("folder") or "")
        items = []
        for f in event.data.get("files") or []:
            if not isinstance(f, Mapping) or not f.get("path") or not folder.is_absolute():
                continue
            path = shared_path(folder, f["path"])
            if is_code(path.name):
                continue
            kind, mime = _file_kind(path.name, f.get("type"))
            items.append({"kind": kind, "source": "share", "path": str(path), "name": f.get("name") or path.name,
                          "title": f.get("title"), "mime": mime, "bytes": f.get("bytes")})
        items += [_link_item(link["url"], link.get("title"), "share") for link in event.data.get("links") or []
                  if isinstance(link, Mapping) and link.get("url")]
        await self._record(event, items, turn_id=event.turn_id)

    async def _turn_wrote(self, event: StoredEvent) -> None:
        engine = self._engine()

        def read(conn) -> tuple[str | None, list[tuple], tuple | None]:
            spec = conn.execute("SELECT spec FROM sessions WHERE id = ?", (event.session_id,)).fetchone()
            cwd = json.loads(spec[0]).get("cwd") if spec else None
            steps = conn.execute(
                "SELECT type, json_extract(data, '$.call_id'), json_extract(data, '$.kind'), "
                "json_extract(data, '$.target'), json_extract(data, '$.status'), json_extract(data, '$.size') "
                "FROM events WHERE turn_id = ? AND type IN ('step.tool', 'step.tool_done') ORDER BY seq",
                (event.turn_id,)).fetchall()
            reply = conn.execute(
                "SELECT m.id FROM messages m JOIN turns t ON t.id = ? WHERE m.chat_id = ? AND m.thread_ts IS ? "
                "AND m.author_kind = 'agent' AND m.author_session_id = ? AND m.created_at >= t.started_at "
                "ORDER BY m.seq DESC LIMIT 1",
                (event.turn_id, event.chat_id, event.thread_ts, event.session_id)).fetchone()
            return cwd, steps, reply
        cwd, steps, reply = await engine.store.read(read)
        started: dict[str, tuple[str, str]] = {}
        wrote: dict[str, tuple[Path, str]] = {}
        for type_, call_id, kind, target, status, _size in steps:
            if type_ == "step.tool":
                if kind in WRITE_KINDS and target:
                    started[call_id] = (kind, target)
                continue
            if status != "ok" or call_id not in started:
                continue
            target = started[call_id][1]
            path = Path(target) if os.path.isabs(target) else Path(cwd or "/") / target
            if not path.is_absolute():
                continue
            path = Path(os.path.normpath(path))
            if _skipped(path):
                continue
            if str(path) not in wrote or started[call_id][0] == "create_file":
                wrote[str(path)] = (path, started[call_id][0])
        message_id = reply[0] if reply else None
        for hook in self.after_turn:          # not under the chat's lock: a listener may take its time
            task = asyncio.ensure_future(_hooked(hook, event, list(wrote.values()), message_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        # The files themselves aren't artifacts; what the turn shared before its reply now points at the reply.
        await self._record(event, [], turn_id=event.turn_id, message_id=message_id, tie_turn=True)

    # ── writing rows ─────────────────────────────────────────────────────

    async def _record(self, event: StoredEvent, items: list[dict[str, Any]], *, turn_id: str | None = None,
                      message_id: str | None = None, tie_turn: bool = False) -> None:
        if not items and not (tie_turn and message_id):
            return
        await self._engine().write(lambda w: write_items(w, event.chat_id, event.thread_ts, items, turn_id=turn_id,
                                                         message_id=message_id, tie_turn=tie_turn))

    async def _backfill(self) -> None:
        """Once per start, idempotently: what threads listed in their results
        before results were artifacts (``result_items``) becomes ``result``
        rows, and a link a reply carried that its thread's result summary
        names (not a loopback address) is promoted. No row's time changes."""
        def read(conn) -> tuple[list[tuple], list[tuple]]:
            submitted = conn.execute(
                "SELECT k.chat_id, k.thread_ts, json_extract(s.spec, '$.cwd'), r.artifacts, r.summary, r.created_at "
                "FROM results r JOIN tasks k ON k.id = r.task_id LEFT JOIN sessions s ON s.id = r.submitted_by "
                "WHERE k.thread_ts IS NOT NULL ORDER BY r.created_at").fetchall()
            linked = conn.execute("SELECT id, chat_id, thread_ts, url FROM made WHERE source = 'reply'").fetchall()
            return submitted, linked
        submitted, linked = await self._engine().store.read(read)
        rows: dict[tuple[str, str], tuple[str, str | None, dict[str, Any]]] = {}
        named: dict[tuple[str, str], set[str]] = {}
        for chat_id, thread_ts, cwd, raw, summary, at in submitted:
            named.setdefault((chat_id, thread_ts), set()).update(url for url, _ in links(summary or ""))
            if not cwd:
                continue
            for item in result_items(cwd, json.loads(raw or "[]")):
                key = (chat_id, _key_of(chat_id, item))
                rows.setdefault(key, (at, thread_ts, item))
        promote = [id_ for id_, chat_id, thread_ts, url in linked
                   if url in named.get((chat_id, thread_ts), ()) and not _loopback(url)]
        if not rows and not promote:
            return

        def write(w: Writes) -> None:
            for (chat_id, id_), (at, thread_ts, item) in rows.items():
                before = w.execute("SELECT source FROM made WHERE id = ?", (id_,)).fetchone()
                if before is None:
                    if w.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone() is not None:
                        _insert(w, id_, 0, chat_id, thread_ts, None, None, item, at)
                elif before[0] not in LISTED_SOURCES:
                    w.execute("UPDATE made SET source = 'result' WHERE id = ?", (id_,))
            for id_ in promote:
                w.execute("UPDATE made SET source = 'result' WHERE id = ? AND source = 'reply'", (id_,))
        await self._engine().write(write)

    # ── copies before a worktree goes ────────────────────────────────────

    async def before_removal(self, chat_id: str, thread_ts: str, tree: Path) -> None:
        """Copy what the thread shared or submitted from ``tree`` to the
        project's ``.xo/made/thread-<ts>/``; failures are logged, never raised (the
        removal goes on, and the item says it no longer exists)."""
        engine = self._engine()
        where = trees.thread_of(tree)
        if where is None:
            return
        project = where[0]
        prefix = os.path.normpath(str(tree)) + os.sep
        rows = await engine.store.read(lambda conn: conn.execute(
            "SELECT id, path FROM made WHERE chat_id = ? AND source IN ('share', 'result') AND copy_path IS NULL "
            "AND path LIKE ? "
            "ESCAPE '\\'", (chat_id, _like_prefix(prefix))).fetchall())
        copied: list[tuple[str, str]] = []
        for id_, path in rows:
            rel = path[len(prefix):]
            target = project / XO_DIRNAME / MADE_DIRNAME / f"{trees.TREE_PREFIX}{thread_ts}" / rel
            try:
                if await asyncio.to_thread(_copy, Path(path), target, project):
                    copied.append((id_, str(target)))
            except OSError as exc:
                log.warning("storm made: couldn't copy %s before its worktree went: %s", path, exc)
        if not copied:
            return

        def write(w: Writes) -> None:
            for id_, target in copied:
                w.execute("UPDATE made SET copy_path = ? WHERE id = ?", (target, id_))
            _announce(w, [i for i, _ in copied], chat_id, thread_ts)
        await engine.write(write)

    # ── the person's view ────────────────────────────────────────────────

    async def listing(self, chat: Mapping[str, Any], *, since: str | None = None, before: str | None = None,
                      thread: str | None = None, pinned: bool | None = None,
                      limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        """The chat's items, the most recently made or touched first: what
        its threads shared or submitted, and anything pinned; a file gone
        for ``GONE_KEPT_DAYS`` leaves it."""
        engine = self._engine()
        since, before = _when(since, "since"), _when(before, "before")
        limit = max(1, min(limit, MAX_LIMIT))
        now = engine.clock.time()
        gone_before = clock_iso(now - GONE_KEPT_DAYS * 86400)

        def read(conn) -> tuple[list[tuple], dict[str, dict]]:
            found = conn.execute(
                f"SELECT {_COLUMNS} FROM made m WHERE chat_id = :chat AND (:thread IS NULL OR thread_ts = :thread) "
                f"AND {_SHOWN} AND (pinned_at IS NOT NULL OR (source IN {LISTED_SOURCES} "
                "AND (gone_at IS NULL OR gone_at >= :gone_before))) AND (:since IS NULL OR updated_at >= :since) "
                "AND (:before IS NULL OR updated_at < :before) "
                "AND (:pinned IS NULL OR (pinned_at IS NOT NULL) = :pinned) "
                "ORDER BY updated_at DESC, seq DESC LIMIT :limit",
                {"chat": chat["id"], "thread": thread, "since": since, "before": before,
                 "pinned": None if pinned is None else int(pinned), "limit": limit,
                 "gone_before": gone_before}).fetchall()
            git = {t: json.loads(s) for t, s in conn.execute(
                "SELECT thread_ts, state FROM thread_git WHERE chat_id = ?", (chat["id"],)).fetchall()}
            return found, git
        found, git = await engine.store.read(read)
        located = await asyncio.to_thread(lambda: [_located(_view(r), git) for r in found])
        changed = [(i["id"], None if i["exists"] else clock_iso(now)) for i in located
                   if i["kind"] in ("file", "image") and (i["gone_at"] is None) != i["exists"]]
        if changed:                                 # a file found gone, or back: the list says so from now
            def mark(w: Writes) -> None:
                for id_, gone_at in changed:
                    w.execute("UPDATE made SET gone_at = ? WHERE id = ?", (gone_at, id_))
            await engine.write(mark)
            when = dict(changed)
            located = [{**i, "gone_at": when[i["id"]]} if i["id"] in when else i for i in located]
        return located

    async def remove(self, chat: Mapping[str, Any], made_id: str) -> dict[str, Any]:
        """Take an item off the chat's list (the file itself stays); sharing
        or submitting it again brings it back."""
        def write(w: Writes) -> bool:
            row = w.execute("SELECT thread_ts FROM made WHERE id = ? AND chat_id = ?", (made_id, chat["id"])).fetchone()
            if row is None:
                return False
            w.execute("DELETE FROM made WHERE id = ?", (made_id,))
            w.append(EVENT, {"items": [], "removed": [made_id]}, chat_id=chat["id"], thread_ts=row[0])
            return True
        if not await self._engine().write(write):
            raise MadeRefused("made_not_found", f"This chat has no made item {made_id!r}.", status=404)
        return {"removed": made_id}

    async def pin(self, chat: Mapping[str, Any], made_id: str, pinned: bool) -> dict[str, Any]:
        engine = self._engine()

        def write(w: Writes) -> tuple | None:
            row = w.execute("SELECT pinned_at FROM made WHERE id = ? AND chat_id = ?", (made_id, chat["id"])).fetchone()
            if row is None:
                return None
            if (row[0] is not None) != pinned:
                w.execute("UPDATE made SET pinned_at = ? WHERE id = ?", (w.now if pinned else None, made_id))
                _announce(w, [made_id], chat["id"], _rows(w, [made_id])[0][3])
            return _rows(w, [made_id])[0]
        row = await engine.write(write)
        if row is None:
            raise MadeRefused("made_not_found", f"This chat has no made item {made_id!r}.", status=404)
        git = await engine.store.read(lambda conn: {t: json.loads(s) for t, s in conn.execute(
            "SELECT thread_ts, state FROM thread_git WHERE chat_id = ? AND thread_ts IS ?",
            (chat["id"], row[3])).fetchall()})
        return await asyncio.to_thread(_located, _view(row), git)

    # ── plumbing ─────────────────────────────────────────────────────────

    def _engine(self) -> Engine:
        if self.engine is None:
            raise MadeRefused("made_unavailable", "Made isn't running in this server yet; retry shortly.", status=503)
        return self.engine

    def _spawn(self, chat_id: str, coro: Awaitable[Any]) -> None:
        async def serially() -> None:
            async with self._locks.setdefault(chat_id, asyncio.Lock()):
                await coro
        task = asyncio.ensure_future(serially())
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("storm made: recording what a thread made failed", exc_info=task.exception())


def write_items(w: Writes, chat_id: str, thread_ts: str | None, items: list[dict[str, Any]], *,
                turn_id: str | None = None, message_id: str | None = None, tie_turn: bool = False) -> list[str]:
    """Record ``items`` as the chat's Made rows in ``w``'s transaction, with
    one ``made`` event for what changed; returns the changed ids."""
    if w.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone() is None:
        return []
    seq = 0                         # the seq of this transaction's event, set once it is appended
    changed: list[str] = []
    for item in items:
        id_ = _key_of(chat_id, item)
        before = w.execute("SELECT source, message_id, turn_id, bytes, mime, title FROM made WHERE id = ?",
                           (id_,)).fetchone()
        if before is None:
            _insert(w, id_, seq, chat_id, thread_ts, message_id, turn_id, item, w.now)
            changed.append(id_)
            continue
        source = max(before[0], item["source"], key=_RANK.get)    # shared beats submitted beats the old sources
        after = (source, before[1] or message_id, turn_id or before[2],
                 item["bytes"] if item["bytes"] is not None else before[3], item["mime"] or before[4],
                 item.get("title") or before[5])
        w.execute("UPDATE made SET source = ?, message_id = ?, turn_id = ?, bytes = ?, mime = ?, title = ?, "
                  "seq = ?, updated_at = ?, gone_at = NULL, thread_ts = coalesce(thread_ts, ?) WHERE id = ?",
                  (*after, seq, w.now, thread_ts, id_))
        changed.append(id_)
    if tie_turn and message_id:     # what the turn shared before its reply now points at the reply
        for (id_,) in w.execute("SELECT id FROM made WHERE turn_id = ? AND message_id IS NULL",
                                (turn_id,)).fetchall():
            w.execute("UPDATE made SET message_id = ? WHERE id = ?", (message_id, id_))
            changed.append(id_)
    if changed:
        _announce(w, sorted(set(changed)), chat_id, thread_ts)
    return changed


def result_items(cwd: str, artifacts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The Made items of a result's artifacts (``submit_result``): its files
    but code, and its links; a commit is never one."""
    items = []
    for artifact in artifacts:
        if artifact.get("kind") == "file" and artifact.get("path"):
            path = shared_path(cwd, artifact["path"])
            if is_code(path.name):
                continue
            kind, mime = _file_kind(path.name, None)
            items.append({"kind": kind, "source": "result", "path": str(path), "name": path.name, "mime": mime,
                          "bytes": artifact.get("bytes")})
        elif artifact.get("kind") == "link" and artifact.get("url"):
            items.append(_link_item(artifact["url"], artifact.get("title"), "result"))
    return items


#: Which source a row keeps when it is recorded again.
_RANK = {"share": 3, "deploy": 3, "result": 2, "write": 1, "reply": 1, "branch": 1}


def record_deploy(w: Writes, chat_id: str, url: str, name: str | None = None, *,
                  thread_ts: str | None = None) -> list[str]:
    """A deployed app's live address (Launchpad's ``public_url``, else its
    ``url``) as the chat's artifact, in ``w``'s transaction: what a deploy
    hands over is always one, whoever pressed Deploy."""
    return write_items(w, chat_id, thread_ts, [_link_item(url, name, "deploy")])


def _link_item(url: str, title: str | None, source: str) -> dict[str, Any]:
    return {"kind": "link", "source": source, "url": url, "name": (title or url)[:300], "title": title,
            "mime": None, "bytes": None}


def _key_of(chat_id: str, item: Mapping[str, Any]) -> str:
    """An item's row id: a link's is its URL's, a branch's its name's, a file's its path's (``file_id``)."""
    key_kind, key = (("link", item["url"]) if item["kind"] == "link" else
                     ("branch", item["name"]) if item["kind"] == "branch" else ("file", item["path"]))
    return item_id(chat_id, key_kind, key)


def _insert(w: Writes, id_: str, seq: int, chat_id: str, thread_ts: str | None, message_id: str | None,
            turn_id: str | None, item: Mapping[str, Any], at: str) -> None:
    w.execute(f"INSERT INTO made ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL)",
              (id_, seq, chat_id, thread_ts, message_id, turn_id, item["kind"], item["source"], item.get("path"),
               item.get("url"), item["name"], item.get("title"), item["mime"], item["bytes"], at, at))


def _loopback(url: str) -> bool:
    host = re.sub(r"^https?://([^/?#]*@)?(\[[^\]]*\]|[^/:?#]*).*$", r"\2", url, flags=re.S).lower()
    return host in LOOPBACK_HOSTS


async def _hooked(hook, event: StoredEvent, wrote: list[tuple[Path, str]], message_id: str | None) -> None:
    try:
        await hook(event, wrote, message_id)
    except Exception:  # noqa: BLE001 - a listener's failure never stops Made's own record
        log.exception("storm made: an after-turn listener failed")


def _announce(w: Writes, ids: list[str], chat_id: str, thread_ts: str | None) -> None:
    """One ``made {items}`` event for the rows the transaction changed; their
    ``seq`` becomes its seq."""
    seq = w.append(EVENT, {"items": [_view(r) for r in _rows(w, ids)]}, chat_id=chat_id, thread_ts=thread_ts)
    marks = ", ".join("?" * len(ids))
    w.execute(f"UPDATE made SET seq = ? WHERE id IN ({marks})", (seq, *ids))


#: SQL: a ``made`` row (``m``) not of a deleted thread (``chats/deletion.py``):
#: hidden from the person's list until the purge removes it.
_SHOWN = ("NOT EXISTS (SELECT 1 FROM threads d WHERE d.chat_id = m.chat_id AND d.ts = m.thread_ts "
          "AND d.deleted_at IS NOT NULL)")


def _rows(conn, ids: Iterable[str]) -> list[tuple]:
    ids = list(ids)
    marks = ", ".join("?" * len(ids))
    return conn.execute(f"SELECT {_COLUMNS} FROM made WHERE id IN ({marks}) ORDER BY updated_at DESC, seq DESC",
                        ids).fetchall() if ids else []


def _view(row: Sequence[Any]) -> dict[str, Any]:
    (id_, _seq, chat_id, thread_ts, message_id, turn_id, kind, source, path, url, name, title, mime, size, copy_path,
     created_at, updated_at, pinned_at, gone_at) = row
    return {"id": id_, "chat_id": chat_id, "kind": kind, "source": source, "path": path, "url": url,
            "name": name, "title": title, "mime": mime, "bytes": size, "thread_ts": thread_ts, "message_id": message_id,
            "turn_id": turn_id, "copy_path": copy_path, "created_at": created_at, "updated_at": updated_at,
            "pinned": pinned_at is not None, "pinned_at": pinned_at, "gone_at": gone_at}


def _located(view: dict[str, Any], git: Mapping[str, dict]) -> dict[str, Any]:
    """Where the item is now (blocking): ``exists``, ``where``, and its
    ``project_id`` and ``relative_path`` when a file lives in a project."""
    out = {**view, "exists": True, "where": None, "project_id": None, "relative_path": None}
    if view["kind"] == "link":
        return out
    if view["kind"] == "branch":
        state = git.get(view["thread_ts"]) or {}
        out.update(exists=bool(state.get("branch_exists")), git={k: state.get(k) for k in (
            "merged", "merged_at", "ahead", "behind", "commits", "pr", "upstream")} if state else None)
        return out
    candidates = [("made", view["path"]), ("copy", view["copy_path"])]
    where = _tree_of(Path(view["path"]))
    if where is not None:
        project, tree = where
        candidates.append(("project", str(project / Path(view["path"]).relative_to(tree))))
    for label, candidate in candidates:
        if candidate and os.path.isfile(candidate):
            out.update(where=label, **address(Path(candidate)))
            try:
                out["bytes"] = os.path.getsize(candidate)
            except OSError:
                pass
            return out
    out.update(exists=False, **address(Path(view["path"])))
    return out


def _tree_of(path: Path) -> tuple[Path, Path] | None:
    """``(project, tree)`` when ``path`` is inside an XO thread's worktree."""
    for parent in path.parents:
        where = trees.thread_of(parent)
        if where is not None:
            return where[0], parent
    return None


def address(path: Path) -> dict[str, Any]:
    """``project_id`` and ``relative_path`` for a file under the projects root
    (both None elsewhere): its address on ``/api/xo-projects/{p}/…``."""
    root = Path(os.path.realpath(project_layout.xo_projects_root()))
    try:
        rel = Path(os.path.realpath(path)).relative_to(root)
    except ValueError:
        try:
            rel = path.relative_to(root)
        except ValueError:
            return {"project_id": None, "relative_path": None}
    parts = rel.parts
    if len(parts) < 2:
        return {"project_id": None, "relative_path": None}
    return {"project_id": parts[0], "relative_path": "/".join(parts[1:])}


def _copy(source: Path, target: Path, project: Path) -> bool:
    """Copy one shared file under ``.xo/made/`` (blocking). Only a regular
    file inside the project, under ``COPY_MAX_BYTES``, is copied."""
    real = Path(os.path.realpath(source))
    root = Path(os.path.realpath(project))
    if root not in real.parents or not real.is_file() or real.stat().st_size > COPY_MAX_BYTES:
        return False
    made = project / XO_DIRNAME / MADE_DIRNAME
    made.mkdir(parents=True, exist_ok=True)
    create_file_exclusive(made / XO_GITIGNORE, GITIGNORE_TEXT.encode("utf-8"))
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(real, target)
    return True


def _like_prefix(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _when(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    parsed = parse_ts(value)
    if parsed is None:
        raise MadeRefused(f"bad_{name}", f"{name} must be an ISO-8601 time, not {value[:40]!r}.", status=400)
    return iso(parsed)
