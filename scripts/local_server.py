"""Run the real Space chat engine without machine-wide integration startup.

Used by the local Coworker launcher. State and workspace roots must be explicit
so this instance cannot migrate another installation's files.
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@asynccontextmanager
async def local_lifespan(app):
    from services.cowork_agent.storm import chats, jobs, stream
    from services.cowork_agent.storm.chats.conversation import Conversation
    from services.cowork_agent.storm.chats.digest import SinceLastTurn
    from services.cowork_agent.storm.chats.recycle import Replacement
    from services.cowork_agent.storm.chats.shared import LateShares
    from services.cowork_agent.storm.chats.summaries import Summaries
    from services.cowork_agent.storm.made import Made
    from services.cowork_agent.storm.local_scope import LocalWorkspaceScope
    from services.cowork_agent.storm.person_edits import PersonEdits
    from services.cowork_agent.storm.review import queue
    from services.cowork_agent.storm.worktrees.service import Worktrees
    from services.project_files import writer_key

    if os.open in os.supports_dir_fd:
        writer_key.ensure()
    bus = stream.listener()
    trees, made, summaries, shares = Worktrees(), Made(), Summaries(), LateShares()
    scope = LocalWorkspaceScope()
    # IntegrityWatch's descriptor-relative walk is POSIX-only. The local
    # runtime still applies the engine's tool policy on every tool call.
    checks = []
    integrity = None
    if os.open in os.supports_dir_fd:
        from services.cowork_agent.storm.review.integrity_watch import IntegrityWatch
        integrity = IntegrityWatch()
        checks.append(integrity)
    restore_signals = lambda: None
    try:
        engine = await queue.boot(
            listeners=[bus], preparers=[scope, trees], checks=checks,
            notes=[Replacement(), PersonEdits(), SinceLastTurn()],
            conversation=Conversation(),
        )
        if engine is None:
            raise RuntimeError("Space's chat engine could not start; check its store or engine lock.")
        # Pause historical project/plain sessions before chat delivery recovers
        # pending messages. The first preparer also fences admission during this scan.
        await scope.hold_existing(engine)
        chat_service = chats.boot(engine, queue.current())
        # Apply a changed workspace root before the owner's next message.
        # Replacement creates an idle successor; only a real wake runs it.
        await chat_service.recycle_if_due(await chat_service.workspace())
        jobs.boot(chat_service)
        trees.start(engine)
        made.start(engine)
        trees.before_removal.append(made.before_removal)
        summaries.start(engine)
        shares.start(engine)
        if integrity is not None:
            integrity.start(engine)
        await stream.attach(bus, engine)
        restore_signals = stream.end_streams_on_exit_signal(asyncio.get_running_loop())
        print("Local Space chat engine ready", flush=True)
        yield
    finally:
        stream.detach()
        restore_signals()
        await trees.stop()
        await made.stop()
        await summaries.stop()
        await shares.stop()
        if integrity is not None:
            await integrity.stop()
        await jobs.shutdown()
        await chats.shutdown()
        await queue.shutdown()
        bus.close()


def main():
    for key in ("QUIRQ_STATE_ROOT", "XO_PROJECTS_ROOT"):
        if not os.getenv(key):
            raise SystemExit(f"Set {key} to an explicit local directory before starting.")
    import uvicorn
    from server import app
    app.router.lifespan_context = local_lifespan
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")), proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
