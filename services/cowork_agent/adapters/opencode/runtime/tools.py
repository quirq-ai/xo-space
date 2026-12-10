"""OpenCode's tool calls (the gate's evaluate messages) as XO's permission requests."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Iterable
from uuid import uuid4

from services.cowork_agent.adapters import contract as c

TOOL_KINDS = {"shell": "command", "read": "read", "glob": "list", "grep": "search", "write": "create_file",
              "edit": "edit_file", "webfetch": "web_fetch", "websearch": "web_search", "subagent": "subagent",
              "question": "ask", "skill": "other", "execute": "other"}
PATH_KEYS = ("filePath", "path", "file_path")
CONTENT_KEYS = ("content", "oldString", "newString", "replaceAll", "patch")
FILE_KINDS = ("create_file", "edit_file", "read")
SUMMARY_MAX = 200


def mcp_of(name: str, servers: Iterable[str]) -> tuple[str, str] | None:
    for server in sorted(servers, key=len, reverse=True):
        if name.startswith(server + "_") and len(name) > len(server) + 1:
            return server, name[len(server) + 1:]
    return None


def kind_of(name: str, servers: Iterable[str] = ()) -> c.ToolKind:
    if mcp_of(name, servers):
        return "mcp"
    return TOOL_KINDS.get(name) or "other"


def _first(args: dict[str, Any], keys: Iterable[str]) -> str | None:
    return next((args[key] for key in keys if isinstance(args.get(key), str) and args[key]), None)


def _digest(args: dict[str, Any]) -> str:
    body = {key: args[key] for key in CONTENT_KEYS if key in args}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def _summary(verb: str, target: str | None) -> str:
    line = " ".join(f"{verb} `{target}`".split()) if target else verb
    return line if len(line) <= SUMMARY_MAX else line[:SUMMARY_MAX - 1] + "…"


def _absolute(path: str, cwd: str) -> str:
    path = os.path.expanduser(path)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))


def _target(kind: str, args: dict[str, Any], cwd: str) -> tuple[str | None, tuple[str, ...]]:
    path = _first(args, PATH_KEYS)
    if kind in FILE_KINDS:
        return path, (_absolute(path, cwd),) if path else ()
    if kind in ("list", "search"):
        where = _absolute(path or cwd, cwd)
        include = args.get("include")
        # a glob names what is read: it joins the path so XO's secret rules see it
        return path, (os.path.join(where, include) if isinstance(include, str) and include else where,)
    return None, ()


def request(msg: dict[str, Any], *, root: str, cwd: str, servers: Iterable[str]) -> c.PermissionRequest:
    servers = tuple(servers)
    name = msg.get("tool") or msg.get("action") or "tool"
    args = msg["input"] if isinstance(msg.get("input"), dict) else {}
    mcp = mcp_of(name, servers)
    kind = kind_of(name, servers)
    path, paths = _target(kind, args, cwd)
    if kind in FILE_KINDS and not paths or kind == "command" and not isinstance(args.get("command"), str):
        kind = "other"
    command = args["command"] if kind == "command" else None
    url = _first(args, ("url",)) if kind == "web_fetch" else _first(args, ("query",)) if kind == "web_search" else None
    writes = kind in ("create_file", "edit_file")
    child = msg.get("session")
    return c.PermissionRequest(
        request_id=str(uuid4()), run=child if child != root else None, call_id=msg.get("call"), tool=name, kind=kind,
        summary=_summary("run" if command else name, command or path or url), input=args, cwd=cwd, paths=paths,
        command=command, url=url, mcp=mcp, content_sha256=_digest(args) if writes else None)
