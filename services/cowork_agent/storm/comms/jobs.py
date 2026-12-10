"""The job tools, for every role (design ch 12 §5.8; ch 11 §14.6; §0.107).

* ``create_job`` only asks: it opens a ``create_job`` review item with the
  exact title, schedule and prompt in plain words, and no job exists until
  the person allows it (``storm/jobs`` registers it then). Its project,
  agent, model and effort are checked first, so the agent hears a mistake
  at once, with what it may choose instead. A title or prompt holding a
  secret is refused: the item is stored redacted (ch 16 §3), so what the
  person reads, allows and registers would differ.
* ``list_jobs`` reads the agent jobs, which are timers (``storm/jobs``);
  ``cancel_job`` turns one off at once, with no approval (it only narrows
  work), recording who and why, in the call's own transaction.

**A job always names a project** (§0.107). A thread or a project
coordinator schedules in its own project; the workspace coordinator, and a
plain chat outside a project, must name one, or are refused with the list of
projects. A plain chat (the person's own) may name any project.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Mapping

from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN
from services.cowork_agent.storm import chats as chats_pkg
from services.cowork_agent.storm.chats import check_pin, rows
from services.cowork_agent.storm.comms import args as a
from services.cowork_agent.storm.comms.calls import CommsError, ToolCall, current_turn
from services.cowork_agent.storm.comms.tools import ID_MAX, NOTE_MAX, TIME_MAX, WORD_MAX
from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.engine.places import project_of
from services.cowork_agent.storm.jobs import SECRET, created_by, schedule
from services.cowork_agent.storm.records import timers
from services.cowork_agent.storm.records.timers import Timer
from services.cowork_agent.storm.redact import redact
from services.cowork_agent.storm.review.items import ItemSpec
from services.cowork_agent.storm.review.tiers import Reason, Tier
from utils.commands import scheduler

#: How many project names a refusal lists.
PROJECTS_LISTED = 30
EVERY = ("every is {seconds: N} to repeat from first_run_at, or null to run once; for calendar times (weekdays, "
         "month ends) give schedule instead.")
GUIDANCE = "Nothing is scheduled until the owner allows it; their answer arrives as a new wake. Keep working."


async def _own_project(t: ToolCall) -> str | None:
    """The project the caller works in, if any: its chat's, or, for a plain
    session, the project folder it runs in."""
    caller = t.caller
    if caller.role == "plain":
        return await asyncio.to_thread(lambda: project_of(caller.cwd).name or None)
    chat = await t.chats.chat(caller.chat_id)
    return chat["project"] if chat["kind"] == rows.PROJECT else None


def _listing(names: list[str]) -> str:
    if not names:
        return "there are none yet"
    more = len(names) - PROJECTS_LISTED
    return ", ".join(names[:PROJECTS_LISTED]) + (f", and {more} more" if more > 0 else "")


async def _scope(t: ToolCall, named: str | None, *, required: bool) -> str | None:
    """The project a call is about: the one named, else the caller's own.
    Only a plain chat may name a project other than its own."""
    own = await _own_project(t)
    if named is None:
        if own is None and required:
            names = await asyncio.to_thread(chats_pkg.project_folders)
            raise CommsError("project_required", f"A job always runs in a project, and you have none of your own: "
                                                 f"name one with project ({_listing(names)}).")
        return own
    if own is not None and named != own and t.caller.role != "plain":
        raise CommsError("not_your_project", f"A {t.caller.role} works with jobs in its own project only, {own}.")
    names = await asyncio.to_thread(chats_pkg.project_folders)
    if named not in names:
        raise CommsError("no_such_project", f"There is no project {named!r}. Projects: {_listing(names)}.")
    return named


def _every(args: Mapping[str, Any]) -> int | None:
    if "every" not in args:
        raise CommsError("missing_argument", "Say when it runs: schedule for calendar times, or every ({seconds: N} "
                                             "to repeat, null to run once) with first_run_at.")
    every = args["every"]
    if every is None:
        return None
    if not isinstance(every, Mapping) or set(every) != {"seconds"}:
        raise CommsError("invalid_schedule", EVERY)
    seconds = every["seconds"]
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise CommsError("invalid_schedule", "every.seconds is a whole number of seconds.")
    return _least(seconds)


def _least(seconds: int | None) -> int | None:
    least = scheduler.min_every_seconds()
    if seconds is None:
        return None
    if seconds < least:
        raise CommsError("invalid_schedule", f"every.seconds must be at least {least}: the scheduler looks once "
                                             "per tick, so a shorter interval can't be kept.")
    return seconds


async def create_job(t: ToolCall) -> dict[str, Any]:
    caller = t.caller
    title = a.text(t.args, "title", limit=scheduler.NAME_MAX)
    prompt = a.text(t.args, "prompt", limit=scheduler.PROMPT_MAX)
    rule = t.args.get("schedule")
    if rule is not None and t.args.get("every") is not None:
        raise CommsError("invalid_schedule", "Give schedule or every, not both.")
    every = _every(t.args) if rule is None else None
    first_run_at = a.text(t.args, "first_run_at", required=rule is None, limit=TIME_MAX)
    named = a.text(t.args, "project", required=False, limit=ID_MAX)
    agent = a.text(t.args, "agent", required=False, limit=WORD_MAX)
    model = a.text(t.args, "model", required=False, limit=WORD_MAX)
    effort = a.text(t.args, "effort", required=False, limit=EFFORT_ID_MAX)
    if effort is not None and not re.fullmatch(EFFORT_ID_PATTERN, effort):
        raise CommsError("invalid_argument", "effort is the CLI's effort id: lowercase letters, digits, '_' and "
                                             "'-'; the runtime's catalog lists them.")
    if not re.fullmatch(scheduler.NAME_PATTERN, title):
        raise CommsError("invalid_argument", "title is 1-64 characters: letters, digits, space, '_', '.', '-', "
                                             "starting with a letter or digit.")
    for field, value in (("title", title), ("prompt", prompt)):
        if redact(value) != value:
            raise CommsError("secret_in_job", SECRET.format(field=field))
    project = await _scope(t, named, required=True)
    chat = await t.chats.project(project)
    t.chats.writable(chat)                  # a retired chat runs nothing (§0.102): never ask for its job
    payload = {"kind": scheduler.KIND_AGENT, "name": title, "chat": chat["id"], "prompt": prompt,
               "every_seconds": every, "first_run_at": first_run_at, "agent": agent, "model": model, "effort": effort}
    try:
        checked, rule = schedule.split({**payload, "schedule": rule})
        job = scheduler.validate_definition(checked)
    except ValueError as exc:
        raise CommsError("invalid_schedule", f"{exc}.") from exc
    _least(job["every_seconds"])
    if rule is not None:
        payload = {**checked, "schedule": rule}     # as checked: the rule with its zone, an interval as every_seconds
    _agent, runtime = await t.chats.runtime_for(agent, "run this job")
    await check_pin(runtime, {}, {"model": model, "effort": effort})
    when = schedule.words({**job, "schedule": rule}, job["every_seconds"])
    chosen = ", ".join(part for part in (agent, model and f"model {model}", effort and f"effort {effort}") if part)
    where = f"{project} with {chosen}" if chosen else project

    def fn(w: Writes) -> dict[str, Any]:
        t.chats.writable(rows.get_chat(w, chat["id"]))        # read again: it may have been retired meanwhile
        item = t.chats.queue.open_item(w, ItemSpec(
            kind="create_job", title=f"Schedule “{title}” in {where}: {when[:1].lower()}{when[1:]}",
            origin="agent", session_id=caller.session_id, chat_id=caller.chat_id, thread_ts=caller.thread_ts,
            turn_id=current_turn(w, caller.session_id), epoch=caller.epoch, risk=Tier.NOTABLE,
            risk_reasons=(Reason(Tier.NOTABLE, "runs an agent in a project on a schedule"),),
            detail={"text": f"{when} in {where}: {prompt}", "schedule": when, "project": project, "job": payload}))
        return t.record(w, {"review_id": item, "state": "open", "guidance": GUIDANCE})
    return await t.engine.write(fn)


def _projects(w: Writes) -> dict[str, str]:
    """Each project chat's folder name, by chat id."""
    return dict(w.execute("SELECT id, project_name FROM chats WHERE kind = 'project'").fetchall())


def _view(timer: Timer, project: str | None) -> dict[str, Any]:
    definition, last = timer.definition, timer.last
    armed = timer.state == "armed"
    return {"job_id": timer.id, "title": definition["name"], "project": project,
            "every": {"seconds": timer.every_s} if timer.every_s else None,
            "schedule": schedule.words(definition, timer.every_s),
            "next_run_at": timer.due_at if armed else None, "enabled": armed,
            "last_run": {"at": last.get("at"), "status": last.get("status"), "thread_id": last.get("thread_ts"),
                         "reason": last.get("reason")} if last else None,
            "created_by": created_by(timer)}


async def list_jobs(t: ToolCall) -> dict[str, Any]:
    named = a.text(t.args, "project", required=False, limit=ID_MAX)
    project = await _scope(t, named, required=False)

    def fn(w: Writes) -> dict[str, Any]:
        names = _projects(w)
        return {"jobs": [_view(timer, names.get(timer.chat_id)) for timer in timers.jobs(w)
                         if project is None or names.get(timer.chat_id) == project]}
    return await t.write(fn)


async def cancel_job(t: ToolCall) -> dict[str, Any]:
    caller = t.caller
    job_id = a.text(t.args, "job_id", limit=ID_MAX)
    reason = a.text(t.args, "reason", limit=NOTE_MAX)
    project = await _scope(t, None, required=False) if caller.role != "plain" else None

    def fn(w: Writes) -> dict[str, Any]:
        if caller.thread_ts is not None and rows.run_of(w, caller.thread_ts)["try"]:
            raise CommsError("try_read_only", "A Try only reads; it can't turn a job off.")
        timer = timers.get(w, job_id)
        chat = rows.get_chat(w, timer.chat_id) if timer is not None and timer.job is not None else None
        if chat is None or (project is not None and chat.get("project") != project):
            raise CommsError("no_such_job", f"There is no job {job_id!r} you can reach; list_jobs shows them.")
        timers.end(w, timer, state="cancelled", reason=f"Turned off by session {caller.session_id}: {reason}",
                   actor=caller.session_id)
        return {"ok": True, "job_id": job_id, "enabled": False}
    return await t.write(fn)
