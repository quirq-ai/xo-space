"""``list_models``: the runtimes a new thread may run on, and one runtime's
models and efforts, read live from its kept catalog so a session never
carries a stale one (create_task's text names only the runtimes)."""

from __future__ import annotations

from typing import Any

from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import CommsError, ToolCall
from services.cowork_agent.storm.comms.tools import WORD_MAX
from services.errors import ServiceError

#: What a catalog is read for, in the sentence that refuses it.
PURPOSE = "list its models"
#: The models feature's behaviour of a runtime whose default is the model it ran last.
LAST_USED = "default_is_last_used"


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
    runtime = t.engine.runtime(agent)
    models = runtime.features().features.get("models") if runtime is not None else None
    listed = {"agent": agent, "default_is_last_used": getattr(models, "behaviour", None) == LAST_USED,
              "models": [_model(m) for m in catalog.offered()]}
    return await t.write(lambda w: listed)


def _model(m: ModelInfo) -> dict[str, Any]:
    efforts = m.effort_options if m.takes_effort else ()
    return {"id": m.id, "name": m.name, "description": m.description, "is_default": m.is_default,
            "default_effort": m.default_effort if m.takes_effort else None,
            "efforts": [{"id": o.id, "label": o.label, "description": o.description} for o in efforts]}
