"""grok over ACP (``grok agent stdio``), checked live on 11-27 with its
subscription login: its tool names, its question request and its mid-turn
messages are its own additions to ACP, declared here. Its plan's usage it
shows only in its own app (``grok usage``: "can't show your plan's usage
here yet"), so XO has its per-turn token counts and no plan windows: a
known vendor limit (docs/known-issues.md, local)."""

import asyncio
import re
import tempfile

from services.cowork_agent.acp.runtime import AcpRuntime
from services.cowork_agent.adapters.contract import ModelInfo, RuntimeFailure
from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.kept_check import KeptProbe, saved_models, stamp
from services.cowork_agent.adapters.questions import native_answer, options as question_options
from services.cowork_agent.adapters.grok_build import lifecycle
from services.cowork_agent.adapters.grok_build.lifecycle import AUTH_ENV, BINARIES, EXTRA_ENV, PATH_ENV
from utils.commands import safe_arg
from .. import grants, history
from . import model_probe

MODELS_FAILURE_TTL_S = 30
KEEP_WAITING_S = 5
#: Where XO has grok compact a coordinator, in percent of its window: an undocumented env that wins over
#: ``[session] auto_compact_threshold_percent`` in its config.toml (grok 1.0.116, 2026-12-22: it compacted
#: at 60% under 50 and not at 90% under 95). Its replace point is half of it.
COMPACT_ENV, COORDINATOR_COMPACT_AT = "GROK_AUTO_COMPACT_THRESHOLD_PERCENT", 80
REPLACE_AT = "*:40%:inferred"
_STATUS = re.compile(r"\(status (\d{3})")


class GrokRuntime(AcpRuntime):
    name = "grok_build"
    identity = "grok.com"
    history = history
    lifecycle = lifecycle
    login_command = "grok login --device-auth"
    path_env = PATH_ENV
    binaries = BINARIES
    config_globs = (".grok/**", ".claude/**", ".cursor/**", ".mcp.json")
    extra_env = EXTRA_ENV
    auth_env = AUTH_ENV
    takes_effort = True
    #: Its tools (``_meta["x.ai/tool"].name``, the PreToolUse ``tool_name``) and how XO reviews each.
    tool_kinds = {"run_terminal_command": "command", "search_replace": "edit_file", "write_file": "create_file",
                  "read_file": "read", "list_dir": "list", "grep": "search", "web_fetch": "web_fetch",
                  "web_search": "web_search", "delete_file": "delete_file", "ask_user_question": "ask",
                  "spawn_subagent": "subagent", "todo_write": "plan"}
    #: ``search_tool`` looks a tool up in its MCP catalog (names and descriptions), its only way to learn
    #: an MCP tool's catalog key; claude's ToolSearch, which claude never asks about, is the same lookup.
    #: ``todo_write`` is its own to-do list, which it can't be started without.
    internal_tools = frozenset({"search_tool", "todo_write"})
    replace_at = (REPLACE_AT,)

    def __init__(self):
        super().__init__()
        self._models = KeptProbe[list[ModelInfo]]("Grok's model list", retry_after_s=MODELS_FAILURE_TTL_S,
                                                   wait_s=model_probe.TIMEOUT_S + model_probe.DELETE_TIMEOUT_S
                                                   + KEEP_WAITING_S, persist="grok_build-models",
                                                   restore=saved_models)

    async def models(self):
        binary = self.binary()
        env = await asyncio.to_thread(base_env, names=self.extra_env + self.auth_env)
        key = await asyncio.to_thread(stamp, [binary, *lifecycle.login_files(env)],
                                      {name: env.get(name, "") for name in self.auth_env})

        async def read():
            with tempfile.TemporaryDirectory(prefix="xo-grok-probe-") as folder:
                return await model_probe.models(binary, cwd=folder)
        return list(await self._models.get(key, read))

    def login_fingerprint(self):
        return lifecycle.login_fingerprint(base_env(names=self.extra_env + self.auth_env))

    def tool_name(self, call):
        tool = (call.get("_meta") or {}).get("x.ai/tool")
        name = tool.get("name") if isinstance(tool, dict) else None
        return name if isinstance(name, str) else call.get("name")

    def invoked(self, name, args):
        """grok calls every MCP tool through its ``use_tool`` (``~/.grok/docs/user-guide/07-mcp-servers.md``):
        ``tool_name`` is the catalog key (``server__tool``) and ``tool_input`` its arguments; its
        ``session/request_permission`` names ``use_tool``, its PreToolUse hook the tool it calls. Its
        other form reads the call from a file (``file``) XO doesn't see, so that one stays ``use_tool``."""
        if name.lower() != "use_tool" or not isinstance(args, dict) or "file" in args:
            return name, args
        tool, given = args.get("tool_name"), args.get("tool_input", {})
        if not isinstance(tool, str) or not tool.strip() or not isinstance(given, dict):
            return name, args
        return tool.strip(), given

    def outcome(self, raw):
        """Its MCP tools answer in ``rawOutput`` alone."""
        answer = raw.get("output")
        return raw.get("exit_code"), answer.get("OkayOutput") if isinstance(answer, dict) else None

    def requests(self):
        return {"_x.ai/ask_user_question": _ask}

    def context(self, session, result):
        """grok sends no ``usage_update``. Its ``session/prompt`` result's ``_meta`` counts the turn's last
        model call (``inputTokens``, its whole prompt, and ``totalTokens``, that plus its answer) beside the
        turn's sums (``usage``); the window is its model's ``totalContextTokens`` in ``session/new``."""
        meta = result.get("_meta") if isinstance(result, dict) else None
        used = meta.get("totalTokens") if isinstance(meta, dict) else None
        model, _effort = session.running()
        size = next((entry["_meta"].get("totalContextTokens") for entry in session.models.get("availableModels") or ()
                     if isinstance(entry, dict) and entry.get("modelId") == model
                     and isinstance(entry.get("_meta"), dict)), None)
        if isinstance(used, int) and isinstance(size, int) and size > 0:
            return used, size
        return None

    def notified(self, session, method, update):
        """grok's chunks carry no message id: it says here that a response ended, or is asked for again."""
        kind = update.get("sessionUpdate") if method == "_x.ai/session_notification" else None
        if kind == "response_completed":
            session.responded()
        elif kind == "retry_state" and update.get("error_type") == "empty_response":
            session.finish()                # it would ask 15 times, for minutes
        elif kind == "retry_state" and update.get("type") == "retrying":
            status = _STATUS.search(str(update.get("reason")))
            session.retrying(int(status[1]) if status else None)

    def session_env(self, spec):
        return {COMPACT_ENV: str(COORDINATOR_COMPACT_AT)} if spec.replaced_when_full else {}

    @staticmethod
    async def steer(session, text):
        """``_x.ai/interject``: grok reads the message at its next step of the running turn, and drops it
        when the turn is cancelled first. It answers ``{"result": {"status": "queued"}}`` (1.0.116)."""
        try:
            result = await session.call("_x.ai/interject", {"sessionId": session.native_id, "text": text})
        except (RuntimeFailure, TimeoutError):
            return False
        answer = result.get("result") if isinstance(result, dict) else None
        if not isinstance(answer, dict) or answer.get("status") != "queued":
            return False
        session.joined(text)
        return True

    @staticmethod
    def plugin(ready, review):
        return "plugin.json", {event: [{"hooks": [{"type": "command", "command": cmd, "failClosed": True}]}]
                               for event, cmd in (("SessionStart", ready), ("PreToolUse", review))}

    async def open(self, spec, host, *, session_id):
        if spec.permissions.mode == "auto" and any(
            s.name == "xo_comms" and s.auto_approve and "reply" in s.terminal_tools for s in spec.mcp_servers
        ):
            self.check(spec)
            await grants.ensure(grants.config(spec.env), host)
        return await super().open(spec, host, session_id=session_id)

    def session_meta(self, spec):
        mode = spec.permissions.mode
        meta = {"autoMode": mode == "auto", "yoloMode": mode == "bypass"}
        if spec.system_prompt and not spec.resume:
            meta["rules"] = spec.system_prompt.text
        return meta

    def arguments(self, spec, guard=None):
        args = ["agent", "--no-leader"]
        if guard:
            args.extend(["--plugin-dir", str(guard.folder)])
        if spec.model:
            args.extend(["--model", safe_arg(spec.model)])
        if spec.effort:
            args.extend(["--reasoning-effort", safe_arg(spec.effort)])
        return [*args, "stdio"]


async def _ask(session, params):
    """``_x.ai/ask_user_question``: its questions to the person. Its answer
    maps each question's text to the chosen label (``outcome: accepted``);
    one left unanswered is ``cancelled``. A multi-select answer is sent as its
    labels joined by ", ": grok takes a string per question (its single-choice
    form, the only one seen)."""
    raw = params.get("questions") if isinstance(params.get("questions"), list) else []
    asked = [(str(n), q, *question_options(q.get("options"))) for n, q in enumerate(raw)
             if isinstance(q, dict) and isinstance(q.get("question"), str)]
    questions = [{"id": qid, "header": None, "question": q["question"], "options": opts,
                  "multi": bool(q.get("multiSelect")), "secret": False} for qid, q, opts, _ in asked]
    answer = await session.ask(questions, call_id=params.get("toolCallId"))
    if not answer:
        return {"outcome": "cancelled"}
    answers = {}
    for qid, q, _opts, originals in asked:
        given = native_answer(answer.get(qid), originals)
        if isinstance(given, (list, tuple)):
            given = ", ".join(map(str, given))
        if given is not None:
            answers[q["question"]] = str(given)
    return {"outcome": "accepted", "answers": answers} if answers else {"outcome": "cancelled"}


_runtime = GrokRuntime()


def runtime():
    return _runtime
