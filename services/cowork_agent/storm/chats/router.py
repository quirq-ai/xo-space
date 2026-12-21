"""The router: who decides where the person's message on a timeline goes
(design ch 11 §3, §14.1–§14.4, §14.7; §0.47–§0.52).

* **One Space-wide setting** (``space_settings['router']``), which a chat may
  override (its ``intelligence`` row's ``routing``). On by default: with no
  decision model chosen, the chat's coordinator routes (``agent``). ``off``
  refuses new timeline messages (409 ``router_off``). No env switches.
* **Decision models** are connected like provider keys: a provider, a model
  and an API key, kept in ``router.env`` (``services/decision_models/keys``),
  never shown again. A decision model only routes (forward, start a thread,
  follow up a thread), on the coordinator's behalf through the same comms
  tools; when it abstains, is unsure or fails, the message goes to the
  coordinator with a note saying why (D12).
* **Every decision** is a ``router_decisions`` row, the PoC's shape, whoever
  made it.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, Mapping

import services.decision_models as dm
from services.cowork_agent.adapters.contract import ModelInfo
from services.cowork_agent.storm.chats import rows
from services.cowork_agent.storm.engine import Engine, Writes
from services.cowork_agent.storm.engine.catalog import Catalog
from services.decision_models import keys
from services.errors import ServiceError

OFF, AGENT, DECISION = "off", "agent", "decision"
MODES = (OFF, AGENT, DECISION)
ROUTER_KEY = "router"
MODELS_KEY = "router.models"
#: Under this probability a decision model's choice goes to the agent.
DEFAULT_ABSTAIN_BELOW = 0.5
DEFAULT = {"mode": AGENT, "decision_model": None, "abstain_below": DEFAULT_ABSTAIN_BELOW}
API_KEY_MAX = 512
#: An API key is sent in an HTTP header, so it is printable ASCII with no spaces.
API_KEY_CHARS = re.compile(r"[!-~]+")
CONTENT_MAX = 4000
TITLE_FROM_TEXT = 60
THREADS_ASKED = 20
SCHEMA = 1

#: A coordinator's comms tool, as the routing action it records (PoC).
ACTION_OF = {"create_task": "start_thread", "message_thread": "message_thread", "post_message": "answer",
             "react": "react", "no_reply_needed": "no_reply", "forward_to_project": "forward",
             "no_such_project": "no_such_project", "propose_project": "propose_project"}


def action_of(call: Mapping[str, Any]) -> str | None:
    """The routing action a coordinator's comms call (its ``comms.call``
    event's data) records, or None: an ``ask`` to the workspace is one, an
    ask to the founder isn't."""
    if call.get("tool") == "ask":
        return "ask_workspace" if call.get("to") == "workspace" else None
    return ACTION_OF.get(call.get("tool"))

INTENT_ID, THREAD_ID, PROJECTS_ID = "intent", "thread", "projects"
#: The workspace's first question: is the message work for a project, or the workspace coordinator's to answer?
ASKS_ID = "asks"
#: The setup questions: a new thread's model and effort (ch 11 §3.3, §0.105).
MODEL_ID, EFFORT_ID = "model", "effort"
#: A choice question needs two options at least (Sage takes 2 to 120); with
#: one, it is the answer.
MIN_OPTIONS = 2
#: A model option's text, its name and what the runtime says it is for, at
#: most this long: enough for a sentence, so a classifier tells them apart.
OPTION_TEXT_MAX = 120
#: Why a thread a decision model starts has no model and effort of its choosing.
UNSURE = "The decision model that routed this message wasn't sure which model and effort fit the work"
NOT_ASKED = ("The thread agent's models couldn't be read when the decision model routed this message, so it wasn't "
             "asked to choose them")
INTENTS = {
    "new_task": "asks for new work that changes the project: code, files, a fix, a feature, a PR",
    "follow_up": "adds to or changes work already under way in one of this project's threads",
    "question": "asks a question about the project that can be answered without changing it",
    "chat": "a greeting, thanks, or a remark that asks for nothing",
}
NO_THREAD = "none"
#: What a message to the workspace asks for. Only work is forwarded; the rest is the workspace coordinator's own.
WORKSPACE_ASKS = {
    "work": "asks for work to be done in a project: change its code or files, build, fix, run or ship something there",
    "answer": "asks a question, an opinion, advice, a plan, a status or a comparison, even about a project",
    "chat": "a greeting, thanks, or a remark that asks for nothing",
}


class RouterRefused(ServiceError):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(code, message, status=status)


# ── settings ─────────────────────────────────────────────────────────────────

def read_setting(conn, key: str, default: Any) -> Any:
    row = conn.execute("SELECT value FROM space_settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def read_settings(conn, prefix: str) -> dict[str, Any]:
    """Every setting whose key starts with ``prefix``, by the rest of its key."""
    return {key[len(prefix):]: json.loads(value) for key, value in conn.execute(
        "SELECT key, value FROM space_settings WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))}


def write_setting(w: Writes, key: str, value: Any) -> None:
    w.execute("INSERT INTO space_settings (key, value, updated_at) VALUES (?, json(?), ?) ON CONFLICT (key) "
              "DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at", (key, json.dumps(value), w.now))
    w.append("settings", {"key": key, "value": value})


def space_router(conn) -> dict[str, Any]:
    return {**DEFAULT, **read_setting(conn, ROUTER_KEY, {})}


def chat_override(conn, chat_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT routing FROM intelligence WHERE scope = 'chat' AND scope_id = ?", (chat_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def effective(conn, chat_id: str) -> dict[str, Any]:
    """What routes this chat: its own override, else the Space's (§0.52)."""
    return {**space_router(conn), **(chat_override(conn, chat_id) or {})}


def check(conn, mode: str, decision_model: str | None) -> None:
    """A routing choice the Space can make: a known mode; a connected
    decision model for ``decision``."""
    if mode not in MODES:
        raise RouterRefused("bad_mode", f"mode is one of {', '.join(MODES)}.")
    if mode == DECISION:
        if decision_model not in read_setting(conn, MODELS_KEY, {}):
            raise RouterRefused("model_not_connected", "Connect that decision model first "
                                                       "(POST /api/chat/router/models), then choose it.")
    elif decision_model is not None:
        raise RouterRefused("bad_mode", "decision_model goes with mode decision.")


async def get(engine: Engine) -> dict[str, Any]:
    return await engine.store.read(space_router)


async def put(engine: Engine, *, mode: str, decision_model: str | None,
              abstain_below: float = DEFAULT_ABSTAIN_BELOW) -> dict[str, Any]:
    if not 0.0 <= abstain_below <= 1.0:
        raise RouterRefused("bad_threshold", "abstain_below is a probability, from 0 to 1.")

    def save(w: Writes) -> dict[str, Any]:
        check(w, mode, decision_model)
        value = {"mode": mode, "decision_model": decision_model, "abstain_below": abstain_below}
        write_setting(w, ROUTER_KEY, value)
        return value
    return await engine.write(save)


# ── decision models ──────────────────────────────────────────────────────────

def _provider(provider: str) -> dm.Provider:
    try:
        return dm.provider(provider)
    except ValueError:
        raise RouterRefused("unknown_provider", f"There is no decision model {provider!r}; choose one of "
                                                f"{', '.join(dm.PROVIDERS)}.", status=404) from None


async def models(engine: Engine) -> list[dict[str, Any]]:
    """Each provider, its model and whether it is connected; never a key."""
    chosen = await engine.store.read(lambda conn: read_setting(conn, MODELS_KEY, {}))
    out = []
    for provider, spec in dm.PROVIDERS.items():
        connected = provider in chosen and await asyncio.to_thread(keys.read, spec.env_key) is not None
        out.append({"id": provider, "provider": provider, "label": spec.label, "docs_url": spec.docs_url,
                    "model": chosen.get(provider, {}).get("model") or spec.default_model, "connected": connected})
    return out


async def connect(engine: Engine, *, provider: str, model: str | None, api_key: str) -> list[dict[str, Any]]:
    spec = _provider(provider)
    value = api_key.strip()
    if len(value) > API_KEY_MAX or not API_KEY_CHARS.fullmatch(value):
        raise RouterRefused("invalid_key", "That doesn't look like an API key (one line of letters, digits and "
                                           "symbols, no spaces).")
    await asyncio.to_thread(keys.write, spec.env_key, value)

    def save(w: Writes) -> None:
        chosen = read_setting(w, MODELS_KEY, {})
        write_setting(w, MODELS_KEY, {**chosen, provider: {"model": model or spec.default_model}})
    await engine.write(save)
    return await models(engine)


async def disconnect(engine: Engine, provider: str) -> list[dict[str, Any]]:
    """Forget the key; a Space or chat routing with it falls back to the agent."""
    spec = _provider(provider)

    def save(w: Writes) -> None:
        chosen = read_setting(w, MODELS_KEY, {})
        write_setting(w, MODELS_KEY, {k: v for k, v in chosen.items() if k != provider})
        router = space_router(w)
        if router["decision_model"] == provider:
            write_setting(w, ROUTER_KEY, {**router, "mode": AGENT, "decision_model": None})
    await engine.write(save)
    await asyncio.to_thread(keys.write, spec.env_key, None)
    return await models(engine)


# ── decisions ────────────────────────────────────────────────────────────────

#: The route of a decision a model is still making (``settle`` replaces it).
PENDING: Mapping[str, Any] = {"pending": True}


def record(w: Writes, *, chat_id: str, message_id: str, decided_by: str, route: Mapping[str, Any]) -> str:
    decision_id = f"rdec_{uuid.uuid4().hex[:16]}"
    w.execute("INSERT INTO router_decisions (id, chat_id, message_id, decided_by, route, created_at) "
              "VALUES (?, ?, ?, ?, json(?), ?)", (decision_id, chat_id, message_id, decided_by,
                                                   json.dumps({"schema": SCHEMA, **route}), w.now))
    return decision_id


def settle(w: Writes, decision_id: str, route: Mapping[str, Any]) -> None:
    """A pending decision's route, once made."""
    w.execute("UPDATE router_decisions SET route = json(?) WHERE id = ?",
              (json.dumps({"schema": SCHEMA, **route}), decision_id))


def title_from(text: str) -> str:
    """A thread's title when a decision model starts it: its first sentence."""
    # A sentence ends at . ! ? before a space or the end, or at a line break: never inside a word
    # ("todo.txt", "v1.2"; live run 4 cut "Create a file todo.txt…" to "Create a file todo").
    first = re.split(r"[.!?](?=\s|$)|\n", text.strip(), maxsplit=1)[0]
    return (first[:TITLE_FROM_TEXT].rstrip() + ("…" if len(first) > TITLE_FROM_TEXT else "")) or "Thread"


def model_options(catalog: Catalog) -> dict[str, str]:
    """The model question's options, by the id of the model each stands for
    (§0.116): the catalog's offered models (``Catalog.offered``), never the
    CLI's own-choice row. Each option's text is ``option_text``."""
    return {m.id: option_text(m) for m in catalog.offered()}


def effort_text(catalog: Catalog, eid: str) -> str:
    """An effort option's text, in the CLI's own words: its label and description (the id when it has none)."""
    option = catalog.effort_option(eid)
    if option is None:
        return eid
    text = f"{option.label}: {option.description}" if option.description else option.label
    return text if len(text) <= OPTION_TEXT_MAX else text[:OPTION_TEXT_MAX - 1].rstrip() + "…"


def option_text(model: ModelInfo) -> str:
    """``<name>: <description>`` (the name alone when the runtime gives no
    description), cut to ``OPTION_TEXT_MAX``."""
    text = f"{model.name or model.id}: {model.description}" if model.description else model.name or model.id
    return text if len(text) <= OPTION_TEXT_MAX else text[:OPTION_TEXT_MAX - 1].rstrip() + "…"


def setup_questions(catalog: Catalog) -> list:
    """A new thread's model and effort, as choices over the thread agent's
    catalog (ch 11 §3.3); a choice with one option isn't asked."""
    questions = []
    if len(options := model_options(catalog)) >= MIN_OPTIONS:
        questions.append(dm.Choice(MODEL_ID, "If the message asks for new work, which model should do that work? A "
                                             "more capable model for hard work, a faster and lighter one for a small "
                                             "edit.", options))
    if len(efforts := catalog.all_efforts()) >= MIN_OPTIONS:
        questions.append(dm.Choice(EFFORT_ID, "If the message asks for new work, how much effort does that work need?",
                                   {e: effort_text(catalog, e) for e in efforts}))
    return questions


def project_questions(threads: list[Mapping[str, Any]], catalog: Catalog | None = None) -> list:
    intent = "The content is a message the owner of a software project sent to the project's chat. What does it ask for?"
    if threads:
        # Without the threads in view, "also make it do X" reads as new work.
        listed = "; ".join(f"\"{t['title']}\" ({t['state']})" for t in threads)
        intent += (f" The project's threads so far: {listed}. A message that adds to, corrects or extends the "
                   "work of one of them is a follow-up, even when that thread is resolved.")
    questions = [dm.Choice(INTENT_ID, intent, dict(INTENTS))]
    if threads:
        options = {t["ts"]: f"the thread working on: {t['title']} ({t['state']})" for t in threads}
        options[NO_THREAD] = "none of these threads is about it"
        questions.append(dm.Choice(THREAD_ID, "If the message is about work already under way, which thread is "
                                              "doing that work?", options))
    return questions + (setup_questions(catalog) if catalog is not None else [])


def workspace_questions(projects: Mapping[str, str]) -> list:
    """Whether the message is work, and for which projects: only work for a
    project is forwarded (12-21: "unless the user tags a project or writes
    something that needs to go to the project, the workspace answers")."""
    if not projects:
        return []
    return [dm.Choice(ASKS_ID, "The content is a message the owner sent to the coordinator of a workspace that holds "
                               "several projects. What does it ask for?", dict(WORKSPACE_ASKS)),
            dm.Tags(PROJECTS_ID, "The content is a message to a workspace that holds these projects. Tag every "
                                 "project the message asks to do work in: change its code or files, build, fix, run "
                                 "or ship something there. Do not tag a project it only asks a question about or "
                                 "mentions.", dict(projects))]


def decide(kind: str, result: dm.Result, threshold: float, *, catalog: Catalog | None) -> dict[str, Any]:
    """The model's answers as a route: ``actions`` (empty: the agent takes
    the message), the confidence and the reasons. ``catalog`` is what a new
    thread's model and effort were asked from (None: they weren't)."""
    route: dict[str, Any] = {"provider": result.provider, "actions": [], "reasons": [],
                             "usage": {"input_tokens": result.input_tokens}}
    if kind == rows.WORKSPACE:
        asks = result.answers.get(ASKS_ID)
        if asks is None or asks.abstains(threshold) or asks.chosen != "work":
            route["reasons"].append(asks.error if asks and asks.error else
                                    "unsure whether it asks for work" if asks is None or asks.abstains(threshold) else
                                    f"{asks.chosen}: the workspace coordinator answers it")
            return route
        answer = result.answers.get(PROJECTS_ID)
        chosen = sorted(k for k, v in (answer.applies if answer else {}).items() if v is True)
        if answer is None or answer.error or not chosen:
            route["reasons"].append(answer.error if answer and answer.error else "no project clearly applies")
            return route
        route["actions"] = [{"kind": "forward", "project": p} for p in chosen]
        route["confidence"] = min([asks.probability or 0.0, *(answer.probabilities.get(p, 0.0) for p in chosen)])
        return route
    intent = result.answers.get(INTENT_ID)
    if intent is None or intent.abstains(threshold):
        route["reasons"].append(intent.error if intent and intent.error else "unsure what the message asks for")
        return route
    route["confidence"] = intent.probability
    if intent.chosen == "new_task":
        route["actions"] = [{"kind": "start_thread", **setup(result, threshold, catalog)}]
    elif intent.chosen == "follow_up":
        thread = result.answers.get(THREAD_ID)
        if thread is None or thread.abstains(threshold) or thread.chosen == NO_THREAD:
            route["reasons"].append("a follow-up, but unsure to which thread")
        else:
            route["actions"] = [{"kind": "message_thread", "thread_id": thread.chosen}]
            route["confidence"] = min(intent.probability or 0.0, thread.probability or 0.0)
    else:
        route["reasons"].append(f"{intent.chosen}: it needs words, so the agent answers")
    return route


def setup(result: dm.Result, threshold: float, catalog: Catalog | None) -> dict[str, Any]:
    """A new thread's ``setup {model, effort}`` (no effort for a model that
    takes none) when the model is sure of each it was asked, or of the
    effort alone (asked, and one the default model takes): no model is named
    (the CLI's own runs at it; no default id is pinned). Otherwise
    ``unchosen``, why there is none: the thread then runs on its default and
    says so (§0.105). A question with one option has it as its answer; with
    none (the catalog lists only its own-choice row), an empty setup is (the CLI's own, said nowhere)."""
    if catalog is None or not catalog.models:
        return {"unchosen": NOT_ASKED}
    options = model_options(catalog)
    if not options:                             # only the CLI's own-choice row: nothing was asked, the CLI's own runs
        return {"setup": {}}
    model = _sure(result, MODEL_ID, threshold) if len(options) >= MIN_OPTIONS else next(iter(options), None)
    efforts = catalog.all_efforts()
    effort = _sure(result, EFFORT_ID, threshold) if len(efforts) >= MIN_OPTIONS else next(iter(efforts), None)
    if model is None:                           # sure of the work's effort at most, not of its model
        asked = len(efforts) >= MIN_OPTIONS     # an effort nobody chose says nothing about the work
        if not asked or effort is None or effort not in catalog.efforts(None):
            return {"unchosen": UNSURE}
        return {"setup": {"effort": effort}}
    if not catalog.efforts(model):
        return {"setup": {"model": model}}
    if effort is None:
        return {"unchosen": UNSURE}
    return {"setup": {"model": model, "effort": effort}}


def _sure(result: dm.Result, question: str, threshold: float) -> str | None:
    answer = result.answers.get(question)
    return None if answer is None or answer.abstains(threshold) else answer.chosen


async def classify(*, provider: str, model: str, kind: str, text: str, threads: list[Mapping[str, Any]],
                   projects: Mapping[str, str], threshold: float, catalog: Catalog | None) -> dict[str, Any]:
    """The decision model's route for the message. In a project, ``catalog``
    (the thread agent's, None when it can't be read) is what a new thread's
    model and effort are chosen from."""
    questions = workspace_questions(projects) if kind == rows.WORKSPACE \
        else project_questions(threads[:THREADS_ASKED], catalog)
    started = time.perf_counter()
    result = await dm.ask(provider, text[:CONTENT_MAX], questions, model=model) if questions \
        else dm.Result(provider, {})
    route = decide(kind, result, threshold, catalog=catalog)
    route["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return route


OWNER_ID = "owner"
#: "No project": a name no folder can have.
NO_PROJECT = "/none"


async def owning_project(engine: Engine, chat_id: str, *, proposal: str, projects: Mapping[str, str]) -> dict | None:
    """The duplicate check before a ``create_project`` item (ch 11 §9): when
    the workspace routes with a decision model, does an existing project
    already own the proposed work? A confident match becomes a suggestion on
    the item, never applied by itself; with no model, the coordinator's own
    ``list_projects`` is the check."""
    routing = await engine.store.read(lambda conn: effective(conn, chat_id))
    if routing["mode"] != DECISION or not projects:
        return None
    provider = routing["decision_model"]
    chosen = await engine.store.read(lambda conn: read_setting(conn, MODELS_KEY, {}))
    question = dm.Choice(OWNER_ID, "The content proposes a new project. Does one of the existing projects already "
                                   "own this work?", {**projects, NO_PROJECT: "none of these projects owns it"})
    result = await dm.ask(provider, proposal[:CONTENT_MAX], [question],
                          model=(chosen.get(provider) or {}).get("model") or provider)
    answer = result.answers.get(OWNER_ID)
    if answer is None or answer.abstains(routing["abstain_below"]) or answer.chosen == NO_PROJECT:
        return None
    return {"forward_to": answer.chosen, "probability": answer.probability, "by": provider}
