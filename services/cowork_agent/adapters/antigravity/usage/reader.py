"""
Antigravity (agy)'s usage: where it lives and how it counts. The usage service
(``services/telemetry``) reads it through this module only.

Where: one store per conversation, ``conversations/<uuid>.db`` (agy writes new rows to
its ``-wal`` first), its transcript ``brain/<uuid>/…/transcript_full.jsonl``, and the
index ``conversation_summaries.db`` (each conversation's folder and parent). A store is
rewritten in place, so it is read whole whenever any of these changes.

How it counts:
- a model call is one of the store's ``gen_metadata`` records that has the provider's
  usage (:mod:`tokens`): fresh input, cache read, cache write and output (thinking
  included), dated by the step it produced. These are agy's own records (what it
  reports over ACP), so the figures are exact. A call that failed before the provider
  answered has no usage record, and no entry (never zero tokens);
- a sent message is a ``USER_INPUT`` step; the transcript adds the title (the first
  message) and each call's tool names;
- a sub-agent's conversation (its parent in the index) is ``<root>/<own>``;
- the provider follows from the model (agy runs Gemini, Claude and GPT-OSS models);
- cost: estimated at configured standard API token rates for recognized models.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from threading import Lock
from typing import Iterator, Optional
from urllib.parse import unquote, urlparse

from services.cowork_agent.adapters.antigravity import transcript as _t
from services.cowork_agent.adapters.antigravity.paths import CONVERSATIONS_DIR, transcript_path
from .tokens import UNREAD, read_conversation, store_stamp
from services.telemetry.pricing import table, estimate

PRICING = table("antigravity")
PRICES = PRICING.data
from services.telemetry.records import Call, Prompt, Session, Tool

READ = "whole"

RUNTIME = {
    "label": "Antigravity", "provider": "google", "cost": "estimated", "pricing": PRICES["rates_date"], "order": 30,
    # No path_env: agy's home comes from its manifest (``paths.AGY_HOME``), not a variable.
    "config": {
        "vendor": "google", "path_default": "~/.gemini/antigravity-cli", "path_kind": "dir",
        "path_label": "Antigravity CLI home", "collects": ["Conversations, models and tokens"],
        "never": "No prompt text stored",
    },
}


def _provider_for(model: Optional[str]) -> str:
    low = (model or "").lower()
    if "gemini" in low:
        return "google"
    if "claude" in low:
        return "anthropic"
    if "gpt" in low or "oss" in low:
        return "open"
    return "google"


# ── The index: each conversation's parent and folder ───────────────────────────

_index_kept: tuple[tuple, dict[str, str], dict[str, str]] = ((), {}, {})
_index_lock = Lock()


def _folder(workspace_uris: object) -> Optional[str]:
    try:
        uris = json.loads(workspace_uris) if isinstance(workspace_uris, str) else []
    except ValueError:
        return None
    for uri in uris if isinstance(uris, list) else ():
        if isinstance(uri, str) and uri.startswith("file:"):
            path = unquote(urlparse(uri).path)
            if path:
                return path
    return None


def _index() -> tuple[dict[str, str], dict[str, str]]:
    """(child → parent, conversation → folder), read again only when the index changes."""
    global _index_kept
    db = _t._SUMMARIES_DB
    stamp = store_stamp(db)
    with _index_lock:
        if _index_kept[0] == stamp:
            return _index_kept[1], _index_kept[2]
    parents: dict[str, str] = {}
    folders: dict[str, str] = {}
    if db.is_file():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        except sqlite3.Error:
            con = None
        if con is not None:
            try:
                for query in ("SELECT conversation_id, parent_conversation_id FROM conversation_summaries",
                              "SELECT conversation_id, parent_id FROM conversation_parents"):
                    try:
                        for child, parent in con.execute(query):
                            if isinstance(child, str) and isinstance(parent, str) and parent and parent != child:
                                parents[child] = parent
                    except sqlite3.Error:
                        continue   # an older index without this column or table
                try:
                    for conversation, uris in con.execute(
                            "SELECT conversation_id, workspace_uris FROM conversation_summaries"):
                        folder = _folder(uris)
                        if isinstance(conversation, str) and folder:
                            folders[conversation] = folder
                except sqlite3.Error:
                    pass
            finally:
                con.close()
    with _index_lock:
        _index_kept = (stamp, parents, folders)
    return parents, folders


def _root(conversation_id: str, parents: dict[str, str]) -> str:
    """The top-level conversation a sub-agent's conversation belongs to."""
    seen = {conversation_id}
    current = conversation_id
    while current in parents and parents[current] not in seen:
        current = parents[current]
        seen.add(current)
    return current


def _conversation_id(path: str) -> str:
    name = os.path.basename(str(path))
    return name[:-3] if name.endswith(".db") else name


def _session(conversation_id: str) -> tuple[str, Optional[str]]:
    """The conversation's session (``<root>/<own>`` for a sub-agent's) and its folder."""
    parents, folders = _index()
    root = _root(conversation_id, parents)
    session = conversation_id if root == conversation_id else f"{root}/{conversation_id}"
    return session, folders.get(conversation_id) or folders.get(root)


# ── The contract ──────────────────────────────────────────────────────────────

source_identity = _conversation_id


def discover() -> list[str]:
    """Every conversation store, failed conversations included."""
    try:
        return sorted(str(p) for p in CONVERSATIONS_DIR.glob("*.db") if p.is_file())
    except OSError:
        return []


def stamp(path: str) -> tuple:
    """The store and its ``-wal``, the transcript, and where the index places it."""
    conversation_id = _conversation_id(path)
    try:
        st = os.stat(transcript_path(conversation_id))
        transcript = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        transcript = (0, 0, 0)
    # Reader revision: re-read old step-local tool IDs once, even if files are unchanged.
    return store_stamp(path), transcript, _session(conversation_id), "call-tool-ids-1"


def _transcript_facts(conversation_id: str) -> tuple[str, dict[int, list[str]]]:
    """The first message (the title) and each step's tool names, streamed."""
    title = ""
    tools: dict[int, list[str]] = {}
    try:
        stream = transcript_path(conversation_id).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return title, tools
    with stream:
        for line in stream:
            try:
                step = json.loads(line)
            except ValueError:
                continue
            if not isinstance(step, dict):
                continue
            kind = step.get("type")
            if kind == "USER_INPUT" and not title:
                title = _t.strip_user_request(step.get("content") or "")[:80]
            elif kind == "PLANNER_RESPONSE" and isinstance(step.get("step_index"), int):
                names = list(_t.iter_tool_names(step))
                if names:
                    tools[step["step_index"]] = names
    return title, tools


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def read_whole(path: str) -> Iterator:
    """A conversation's usage records. Raises when its store is there but can't be read,
    so what was read before stays."""
    conversation_id = _conversation_id(path)
    conversation = read_conversation(path)
    if conversation is UNREAD:
        raise OSError(f"agy's conversation store can't be read: {os.path.basename(path)}")
    session, folder = _session(conversation_id)
    title, tools = (_transcript_facts(conversation_id) if conversation.calls or conversation.user_times
                    else ("", {}))
    yield Session(session=session, name=conversation_id, project=folder,
                  title=title or None if "/" not in session else None)
    for at in conversation.user_times:
        yield Prompt(session=session, at=_iso(at))
    for call in conversation.reported:
        if call.at is None:
            continue
        model = call.model or "unknown"
        key = call.message_id or f"{conversation_id}:{call.index}"
        yield Call(session=session, at=_iso(call.at), model=model, fresh=call.fresh_input, output=call.output,
                   cache_read=call.cache_read, cache_write=call.cache_write, id=key, provider=_provider_for(model))
        for n, name in enumerate(tools.get(call.step, []) if call.step is not None else []):
            yield Tool(session=session, id=f"{key}:{n}", at=_iso(call.at), name=name, call=key)


def price(call: Call) -> Optional[float]:
    return estimate(PRICING, call, call.model.partition(" (")[0].lower().replace(" ", "-"))
