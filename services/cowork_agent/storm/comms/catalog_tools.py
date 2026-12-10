"""``list_models``: the runtimes a new thread may run on, and one runtime's
models and efforts, read live from its kept catalog so a session never
carries a stale one (create_task's text names only the runtimes)."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import CommsError, ToolCall
from services.cowork_agent.storm.comms.tools import WORD_MAX
from services.cowork_agent.storm.engine.catalog_rows import agent_rows, last_used
from services.errors import ServiceError

#: What a catalog is read for, in the sentence that refuses it.
PURPOSE = "list its models"


async def list_models(t: ToolCall) -> dict[str, Any]:
    agent = a.text(t.args, "agent", required=False, limit=WORD_MAX)
    chat = await t.chats.chat(t.caller.chat_id) if t.caller.chat_id else None
    agents = await t.chats.thread_agents(chat)
    if agent is None:
        listed = {"runtimes": [{"agent": name, "default": i == 0} for i, name in enumerate(agents)]}
        return await t.write(lambda w: listed)
    if agent not in agents:
        raise CommsError("unknown_runtime", f"{agent} isn't available; runtimes now: {', '.join(agents) or 'none'}.")
    try:
        catalog = await t.chats.catalog(agent, PURPOSE, bounded=True)
    except ServiceError as exc:
        raise CommsError("catalog_unreadable", f"{exc.message}; try again shortly.") from exc
    listed = {"agent": agent, "default_is_last_used": last_used(t.engine.runtime(agent)),
              "models": agent_rows(catalog)}
    return await t.write(lambda w: listed)
