"""Bounded file tools. No process execution, arbitrary paths, or hidden writes."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

from services.cowork_agent.adapters import contract as c
from services.storage.paths import quirq_state_dir

READ_LIMIT = 32000
SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", ".quirq", ".aws", ".ssh", ".azure",
        ".claude", ".codex", ".mcp.json"}
PROTECTED_WRITES = {".xo", ".claude", ".codex", ".mcp.json"}


def _private(path: Path) -> bool:
    state = quirq_state_dir().resolve()
    return (path.is_relative_to(state)
            or any(part.casefold() in SKIP or part.casefold() == ".env"
                   or part.casefold().startswith(".env.") for part in path.parts)
            or path.name.casefold() in {"id_rsa", "id_ed25519", "credentials", "credentials.json"}
            or path.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"})


def definitions(spec: c.SessionSpec) -> list[dict]:
    if spec.tools.preset == "none":
        return []
    tools = [
        ("read_file", "Read a UTF-8 file in the session folder (at most 32,000 characters).",
         {"path": {"type": "string"}}, ["path"]),
        ("list_files", "List files and folders under a relative path in this session's folder.",
         {"path": {"type": "string"}}, []),
        ("search_files", "Find literal text in UTF-8 project files. Returns at most 40 matching lines.",
         {"query": {"type": "string"}, "path": {"type": "string"}}, ["query"]),
    ]
    if writable(spec):
        tools.append(("write_file", "Create or replace a UTF-8 project file. Changes go through XO's permission policy.",
                      {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]))
    denied = set(spec.tools.deny)
    refs = {"read_file": "read", "list_files": "list", "search_files": "search", "write_file": "edit"}
    return [{"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required,
                           "additionalProperties": False}}}
            for name, description, props, required in tools if refs[name] not in denied]


def writable(spec: c.SessionSpec) -> bool:
    return (spec.orchestration != "coordinator" and spec.tools.preset not in ("none", "read_only")
            and spec.permissions.mode not in ("plan", "deny_unasked")
            and spec.permissions.sandbox != "read_only" and not {"edit", "create"}.intersection(spec.tools.deny))


def path_for(spec: c.SessionSpec, value: object) -> Path:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("path must be text")
    root = Path(spec.cwd).resolve()
    path = (root / value).resolve()
    roots = [root, *(Path(p).resolve() for p in spec.add_dirs)]
    if not any(path.is_relative_to(p) for p in roots):
        raise ValueError("The path is outside this session's folders.")
    if _private(path):
        raise ValueError("That path is reserved for configuration or private runtime data.")
    return path


def _read(path: Path) -> str:
    with path.open("r", encoding="utf-8") as handle:
        text = handle.read(READ_LIMIT + 1)
    return text[:READ_LIMIT] + ("\n[truncated]" if len(text) > READ_LIMIT else "")


def _list(path: Path) -> str:
    return "\n".join(p.name + ("/" if p.is_dir() else "") for p in sorted(path.iterdir())
                     if not _private(p.resolve()))[:READ_LIMIT]


def _search(spec: c.SessionSpec, path: Path, query: str) -> str:
    found = []
    count = 0
    for folder, directories, names in os.walk(path, followlinks=False):
        # Windows junctions are not symlinks. Prune every directory before
        # walking it, and validate each resolved file again before reading.
        kept = []
        for name in sorted(directories):
            directory = Path(folder) / name
            if directory.is_symlink() or getattr(directory, "is_junction", lambda: False)():
                continue
            try:
                path_for(spec, str(directory))
                kept.append(name)
            except ValueError:
                pass
        directories[:] = kept
        for name in sorted(names):
            count += 1
            if count > 5000 or len(found) >= 40:
                return "\n".join(found) or "No matches."
            candidate = Path(folder) / name
            if candidate.is_symlink():
                continue
            try:
                safe = path_for(spec, str(candidate))
                for number, line in enumerate(_read(safe).splitlines(), 1):
                    if query in line:
                        found.append(f"{candidate.relative_to(path)}:{number}: {line[:500]}")
                        if len(found) >= 40:
                            break
            except (ValueError, OSError, UnicodeError):
                continue
    return "\n".join(found) or "No matches."


async def execute(spec: c.SessionSpec, host: c.Host, call_id: str, name: str, args: dict) -> c.ToolResult:
    path = path_for(spec, args.get("path", "."))
    if name in ("read_file", "list_files", "search_files"):
        kind = {"read_file": "read", "list_files": "list", "search_files": "search"}[name]
        decision = await host.decide_permission(c.PermissionRequest(
            request_id=call_id, run=None, call_id=call_id, tool=name, kind=kind,
            summary=f"{kind} {path}", input=args, cwd=spec.cwd, paths=(str(path),)))
        if not decision.allow:
            return c.ToolResult(content=decision.message or "XO refused this file read.", is_error=True)
        path = path_for(spec, args.get("path", "."))
    if name == "read_file":
        return c.ToolResult(content=await asyncio.to_thread(_read, path))
    if name == "list_files":
        return c.ToolResult(content=await asyncio.to_thread(_list, path))
    if name == "search_files":
        query = args.get("query")
        if not isinstance(query, str) or not query:
            raise ValueError("query must be nonempty text")
        return c.ToolResult(content=await asyncio.to_thread(_search, spec, path, query))
    if name == "write_file" and writable(spec):
        if any(part.casefold() in PROTECTED_WRITES for part in path.parts):
            raise ValueError("XO metadata and agent configuration cannot be changed by this file tool.")
        content = args.get("content")
        if not isinstance(content, str) or len(content) > 200000:
            raise ValueError("content must be text, at most 200,000 characters")
        decision = await host.decide_permission(c.PermissionRequest(
            request_id=call_id, run=None, call_id=call_id, tool=name,
            kind="edit_file" if path.exists() else "create_file", summary=f"write {path}", input=args,
            cwd=spec.cwd, paths=(str(path),), content_sha256=hashlib.sha256(content.encode()).hexdigest()))
        if not decision.allow:
            return c.ToolResult(content=decision.message or "XO refused this file write.", is_error=True)
        # Resolve again after the approval, so an ordinary symlink change cannot widen scope.
        path = path_for(spec, args["path"])
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, content, encoding="utf-8")
        return c.ToolResult(content=f"Wrote {len(content.encode())} bytes to {path.name}.")
    raise ValueError("This file tool is not allowed for this session.")
