"""The unix-socket gate OpenCode's XO plugin connects back to; messages are JSON lines with an "op"."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

from services.cowork_agent.adapters.contract import RuntimeFailure
from services.storage.layout import run_dir

from .config import CODE_MODE_BUILTINS
from .session import EVENTS

logger = logging.getLogger(__name__)

LINE_LIMIT = 64 * 1024 * 1024
SOCKET_PATH_LIMIT = 104
LOAD_WAIT_S = 15        # OpenCode opens a session before all its plugins, and the models they bring, have loaded
DENIED = {"effect": "deny", "message": "XO couldn't review this call"}

EFFECTS = ("allow", "deny", "ask")
WELCOME = {"op": "welcome", "events": EVENTS, "blocked": CODE_MODE_BUILTINS}    # the plugin's lists: XO's, never a copy

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


def _servers(listed: Any) -> dict[str, Any]:
    if not isinstance(listed, list):
        return {}
    return {entry["name"]: {k: v for k, v in status.items() if k in ("status", "error")}
            for entry in listed if isinstance(entry, dict) and "name" in entry
            for status in [entry.get("status") if isinstance(entry.get("status"), dict) else {}]}


def _verdict(reply: Any) -> dict[str, Any]:
    if not isinstance(reply, dict) or reply.get("effect") not in EFFECTS:
        return DENIED
    return {"effect": reply["effect"], "message": str(reply.get("message") or "")}


class OpencodeGate:
    def __init__(self, required: tuple[str, ...] = ()) -> None:
        self.required = required
        root = run_dir()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.resources = contextlib.ExitStack()
        self.folder = Path(self.resources.enter_context(tempfile.TemporaryDirectory(prefix="opencode-", dir=root)))
        self.socket = self.folder / "gate.sock"
        self.mcp: dict[str, Any] = {}
        self._handler: Handler | None = None
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._greeted = asyncio.Event()
        self._mcp_changed = asyncio.Condition()
        self._lost = False
        self._closing = False

    @property
    def alive(self) -> bool:
        return self._writer is not None and not self._lost and not self._closing

    async def listen(self, handler: Handler) -> None:
        if len(os.fsencode(self.socket)) > SOCKET_PATH_LIMIT:
            raise RuntimeFailure("spec_refused", f"The socket path {self.socket} is longer than {SOCKET_PATH_LIMIT} bytes.")
        self._handler = handler
        self._server = await asyncio.start_unix_server(self._serve, path=str(self.socket), limit=LINE_LIMIT)

    async def activated(self, timeout: float = LOAD_WAIT_S) -> bool:
        try:
            await asyncio.wait_for(self._greeted.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def mcp_until(self, settled: Callable[[dict[str, Any]], bool]) -> None:
        async with self._mcp_changed:
            await self._mcp_changed.wait_for(lambda: settled(self.mcp))

    async def send(self, message: dict[str, Any]) -> bool:
        writer = self._writer
        if writer is None or self._lost:
            return False
        async with self._write_lock:
            try:
                writer.write(json.dumps(message).encode() + b"\n")
                await writer.drain()
            except ConnectionError:
                return False
        return True

    async def close(self) -> None:
        self._closing = True
        if self._server:
            self._server.close()
        tasks = tuple(self._tasks - {asyncio.current_task()})
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._server:
            await self._server.wait_closed()
        self.resources.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._writer is not None:
            writer.close()
            return
        self._writer = writer
        self._track(asyncio.current_task())
        try:
            async for line in reader:
                await self._dispatch(line)
        except (ValueError, ConnectionError):
            pass
        finally:
            self._lose()
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def _dispatch(self, line: bytes) -> None:
        try:
            message = json.loads(line)
            op = message["op"]
        except (ValueError, KeyError, TypeError):
            logger.warning("opencode gate: dropped a malformed line")
            return
        if op == "hello":
            await self._greet()
        elif op == "mcp":
            async with self._mcp_changed:
                self.mcp = _servers(message.get("servers"))
                self._mcp_changed.notify_all()
        elif op == "gate_unloaded":
            self._lose()
        else:
            self._track(asyncio.create_task(self._handle(message)))

    async def _greet(self) -> None:
        await self.send({**WELCOME, "required": self.required})
        self._greeted.set()

    def _lose(self) -> None:
        if self._lost or self._closing:
            return
        self._lost = True
        self._track(asyncio.create_task(self._handle({"op": "gate_lost"})))

    def _track(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _handle(self, message: dict[str, Any]) -> None:
        try:
            reply = await self._handler(message)
        except Exception:
            logger.warning("opencode gate: the handler failed on %s", message["op"], exc_info=True)
            reply = None
        if message["op"] == "evaluate":
            await self.send({"op": "answer", "id": message.get("id"), **_verdict(reply)})
