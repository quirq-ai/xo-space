"""The workspace coordinator's hand in every project (the owner's choice of
12-18: it runs the Space, directing the work in every project itself).

A project's thread tools (``PROXIED``) take a ``project`` argument when the
workspace coordinator calls them. The call then runs as that project's
coordinator would make it: the project's own handler, its scope checks,
hops, wakes and records, unchanged. Only who acted differs. Each such call
is recorded twice in one transaction: on the project coordinator's session
(``acting_for``: the workspace coordinator's session, never a turn of the
project coordinator's own) and on the workspace coordinator's, the call
it made.

What the workspace cites from its own chat (the owner's message a new task
answers, say) is copied into the project's timeline first, each copy with
its true author, as ``forward_to_project`` copies it; a message already in
the project is cited in place. When the call cites one of the owner's own
messages of the workspace chat, the thread it starts or follows up serves a
workspace request (``chats.requests``): its outcome comes back to the
workspace coordinator as a ``status``, as a forward's does. The project's
coordinator hears what was done on its timeline, from XO.

The founder's Stop or pause on the project's coordinator holds these calls
too: the workspace can't act through a scope the founder holds.
"""

from __future__ import annotations

import asyncio
import functools
from typing import Any, Callable, Mapping

from services.cowork_agent.storm import chats as chats_pkg
from services.cowork_agent.storm.chats import attachments, requests, rows
from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import Caller, CommsError, Handler, ToolCall
from services.cowork_agent.storm.comms.tools import (ID_MAX, LINE_MAX, MAX_CITED, TITLE_MAX, WORKSPACE_OPTIONAL,
                                                   WORKSPACE_PROXIED)
from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.engine.model import held_by_founder
from services.cowork_agent.storm.records import intents

WORKSPACE = "workspace-coordinator"
PROJECT = "project-coordinator"
#: The project tools the workspace coordinator calls with ``project``; and its own that run there when it names one.
PROXIED, OPTIONAL = WORKSPACE_PROXIED, WORKSPACE_OPTIONAL
#: What the thread's brief starts with, so it knows who briefed it.
BRIEFED = "Briefed by the workspace coordinator, for the owner. "
#: What the project's timeline says when the workspace acted in it.
TOLD = {"create_task": "The workspace coordinator started a thread here: “{title}”.",
        "message_thread": "The workspace coordinator sent a follow-up to a thread here.",
        "stop_thread": "The workspace coordinator stopped a thread here: {reason}",
        "continue_thread": "The workspace coordinator moved a thread here to another runtime: {reason}"}


def wrap(name: str, handler: Handler) -> Handler:
    """``handler`` as every role calls it; the workspace coordinator's call
    with ``project`` runs in that project."""
    @functools.wraps(handler)
    async def run(t: ToolCall) -> dict[str, Any]:
        if t.caller.role != WORKSPACE or (name in OPTIONAL and not t.args.get("project")):
            return await handler(t)
        return await in_project(t, handler)
    return run


async def in_project(t: ToolCall, handler: Handler) -> dict[str, Any]:
    chats = t.chats
    name = a.text(t.args, "project", limit=ID_MAX)
    if name not in await asyncio.to_thread(chats_pkg.project_folders):
        raise CommsError("no_such_project", f"There is no project {name!r}. Use list_projects, or propose_project "
                                            "for new work.")
    target = await chats.project(name)
    coordinator = await chats.with_coordinator(target, lambda w, session_id: session_id)
    proxy = await _proxy(t, coordinator)
    if hold := chats.engine.holding(intents.chain(coordinator, role=PROJECT, chat_id=target["id"], thread_ts=None)):
        raise CommsError(f"{hold.value}_by_founder", held_by_founder(hold))
    args = {k: v for k, v in t.args.items() if k != "project"}
    ack = None
    if t.name == "create_task":
        ack = a.text(args, "ack", required=False, limit=LINE_MAX)
        args.pop("ack", None)
        args.pop("project_ack", None)           # a line in the project's chat is XO's (``TOLD``), never the agent's
        if isinstance(args.get("instructions"), str):
            args["instructions"] = BRIEFED + args["instructions"]
    if t.name == "create_task" and not args.get("message_id"):
        # Work the workspace starts of its own accord: its own line in the project is the thread's anchor.
        title = a.text(args, "title", limit=TITLE_MAX)
        line = await t.engine.write(lambda w: rows.add_message(
            w, chat_id=target["id"], author_kind="agent", author_id=WORKSPACE, author_session_id=t.caller.session_id,
            text=TOLD["create_task"].format(title=title), extra={"by_workspace": {"session_id": t.caller.session_id}}))
        args["message_id"] = line["id"]
        told_already = True
    else:
        told_already = False
    owners, mapped = await _carry(t, target, args)
    args.update(mapped)

    def after(w: Writes, result: Mapping[str, Any]) -> None:
        thread_id, hop_id = result.get("thread_id"), result.get("hop_id")
        if owners and thread_id and hop_id and not result.get("repeated"):
            requests.open_request(w, hop_id=hop_id, workspace_chat=t.caller.chat_id, project_chat=target["id"],
                                  message=owners[-1])
            requests.link(w, hop_id, target["id"], thread_id)
        said = None if told_already else TOLD.get(t.name)
        if said and not result.get("repeated"):
            rows.add_message(w, chat_id=target["id"], author_kind="system", author_id="xo",
                             text=said.format(title=args.get("title") or "", reason=args.get("reason") or ""),
                             extra={"by_workspace": {"session_id": t.caller.session_id, "tool": t.name,
                                                     **({"thread_id": thread_id} if thread_id else {})}})
        if ack:
            rows.add_message(w, chat_id=t.caller.chat_id, author_kind="agent", author_id=WORKSPACE,
                             author_session_id=t.caller.session_id, text=ack)

    inner = _InProject(chats, proxy, t.name, args, outer=t, project=name, after=after)
    return await handler(inner)


class _InProject(ToolCall):
    """The project coordinator's call, made by the workspace coordinator:
    recording it records both, in the same transaction, then ``after``."""

    def __init__(self, chats: Any, caller: Caller, name: str, args: Mapping[str, Any], *, outer: ToolCall,
                 project: str, after: Callable[[Writes, Mapping[str, Any]], None]) -> None:
        super().__init__(chats, caller, name, args)
        self.outer = outer
        self.project = project
        self.after = after

    def record(self, w: Writes, result: dict[str, Any], **data: Any) -> dict[str, Any]:
        super().record(w, result, **data)
        self.outer.record(w, {**result, "project": self.project}, project=self.project)
        self.after(w, result)
        return {**result, "project": self.project}


async def _proxy(t: ToolCall, coordinator: str) -> Caller:
    row = await t.engine.store.read(lambda conn: conn.execute(
        "SELECT id, role, epoch, agent, chat_id, thread_ts, json_extract(spec, '$.cwd') FROM sessions WHERE id = ?",
        (coordinator,)).fetchone())
    session_id, role, epoch, agent, chat_id, thread_ts, cwd = row
    return Caller(session_id=session_id, role=role, epoch=epoch, agent=agent, chat_id=chat_id, thread_ts=thread_ts,
                  cwd=cwd, acting_for=t.caller.session_id)


async def _carry(t: ToolCall, target: Mapping[str, Any],
                 args: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Copy the workspace's cited messages into the project (one transaction,
    their files first): the owner's own among them, and the arguments with
    each id replaced by its copy's. A message already in the project stays
    cited in place; one of any other chat is refused."""
    anchor = args.get("message_id") if isinstance(args.get("message_id"), str) else None
    listed = a.ids(args, "context_message_ids", limit=MAX_CITED) if "context_message_ids" in args else []
    wanted = list(dict.fromkeys([*([anchor] if anchor else []), *listed]))
    if not wanted:
        return [], {}

    def originals(conn) -> list[dict[str, Any]]:
        found = []
        for message_id in wanted:
            message = rows.get_message(conn, message_id)
            if message is None or message["chat_id"] not in (t.caller.chat_id, target["id"]):
                raise CommsError("no_such_message", f"There is no message {message_id!r} in this chat or in "
                                                    f"project {target.get('project')!r}.")
            found.append(message)
        return found
    found = await t.engine.store.read(originals)
    from_here = [m for m in found if m["chat_id"] == t.caller.chat_id]
    owners = [m for m in from_here if m["author_kind"] == "owner"]
    # A message the workspace already brought here is cited as that copy, so a retried call is the same call.
    earlier = await t.engine.store.read(lambda conn: _copies(conn, target["id"], [m["id"] for m in from_here]))
    fresh = [m for m in from_here if m["id"] not in earlier]
    carried = await attachments.carry(t.chats, [m for m in fresh if m["author_kind"] == "owner"], target)

    def copy(w: Writes) -> dict[str, str]:
        return {m["id"]: rows.forwarded_copy(w, m, chat_id=target["id"], via=["workspace"],
                                             attachments=carried.get(m["id"]))["id"] for m in fresh}
    ids = {**earlier, **(await t.engine.write(copy) if fresh else {})}
    mapped: dict[str, Any] = {}
    if anchor:
        mapped["message_id"] = ids.get(anchor, anchor)
    if listed:
        mapped["context_message_ids"] = [ids.get(m, m) for m in listed]
    return owners, mapped


def _copies(conn, chat_id: str, originals: list[str]) -> dict[str, str]:
    """The latest copy in ``chat_id`` of each of ``originals`` the workspace
    brought there: original id -> copy id."""
    if not originals:
        return {}
    marks = ", ".join("?" * len(originals))
    return {original: copy for copy, original in conn.execute(
        "SELECT id, json_extract(extra, '$.forwarded_from.message_id') FROM messages WHERE chat_id = ? AND "
        f"thread_ts IS NULL AND json_extract(extra, '$.forwarded_from.message_id') IN ({marks}) ORDER BY seq",
        (chat_id, *originals))}
