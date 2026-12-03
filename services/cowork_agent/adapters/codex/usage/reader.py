"""
Codex's usage: where it lives and how it counts. The usage service
(``services/telemetry``) reads it through this module only.

Where: every rollout under ``$CODEX_HOME/sessions/YYYY/MM/DD/`` and
``archived_sessions/`` (an archived thread's calls were still made), found through
``codex.paths.iter_rollouts``. Rollouts only grow, so they are read line by line.

How it counts:
- the session is the first ``session_meta``'s: its ``id``; a sub-agent's names its
  root thread as ``session_id``, so it is ``<root>/<id>`` (a fork's second
  ``session_meta`` is its parent's, and is ignored);
- a model call is a ``token_usage_record`` (one per response, compaction calls
  included), keyed by its ``response_id``. Before a rollout's first record (a codex
  that writes none, or the part of a resumed rollout written before it did) a call
  is an ``event_msg/token_count``'s ``last_token_usage``, skipping one that repeats
  the one before (codex re-sends it with a rate-limit update) and a context reset
  (no input, no output); from the first record on, ``token_count`` repeats it;
- codex's ``input_tokens`` includes the cached part: fresh input is input less
  ``cached_input_tokens``, which is the cache read;
- the model is the call's turn's ``turn_context.model`` (else the latest seen,
  else ``gpt-5``); a sent message is a ``UserMessage`` item (an older codex's
  ``user_message`` event) that isn't codex's own context frame;
- a tool call is a ``function_call``/``custom_tool_call`` (made by the model call
  recorded after it) or the end of a built-in tool (``exec``, ``apply_patch``,
  an MCP tool, web search, image tools), with its error when it failed;
- cost: estimated at configured standard API token rates for recognized models.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Optional

from services.cowork_agent.adapters.codex import paths as _paths
from services.telemetry.pricing import table, estimate

PRICING = table("codex")
PRICES = PRICING.data
from services.telemetry.records import Call, Prompt, Session, Tool, ToolResult

READ = "lines"

RUNTIME = {
    "label": "Codex", "provider": "openai", "cost": "estimated", "pricing": PRICES["rates_date"], "order": 10,
    "config": {
        "vendor": "openai", "path_env": "CODEX_HOME", "path_default": "~/.codex", "path_kind": "dir",
        "path_label": "Codex home", "collects": ["Threads and models", "Token usage", "Tool calls"],
        "never": "No prompt text stored",
    },
}

#: Codex's own context frames, sent as user messages: not a person's.
_INJECTED_USER_PREFIXES = ("<environment_context>", "<user_instructions>")
#: Built-in tools' end events: (tool name, how its failure shows).
_TOOL_ENDS = {
    "exec_command_end": "exec",
    "patch_apply_end": "apply_patch",
    "web_search_end": "web_search",
    "view_image_tool_call": "view_image",
    "image_generation_end": "image_generation",
}


def discover() -> list[str]:
    """Every rollout, archived ones included, in path order."""
    return sorted(str(p) for p in _paths.iter_rollouts(archived=True) if p.is_file())


def _zoned(stamp: object) -> Optional[str]:
    """The record's time when it has a zone (a time without one can't be placed in a day)."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if moment.tzinfo is not None else None


def _user_text(message) -> str:
    """A user message's text: a string, or its content blocks' text."""
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, list):
        return " ".join(b.get("text", "") for b in message
                        if isinstance(b, dict) and isinstance(b.get("text"), str)).strip()
    return ""


def _is_genuine_user(message) -> bool:
    text = _user_text(message)
    return bool(text) and not text.startswith(_INJECTED_USER_PREFIXES)


def _title(text: str) -> str:
    return text[:80] + ("..." if len(text) > 80 else "")


def _usage(raw: object) -> tuple[int, int, int, int]:
    """(input incl. cached, cached, output, cache write), each a non-negative count."""
    raw = raw if isinstance(raw, dict) else {}
    out = []
    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "cache_write_input_tokens"):
        value = raw.get(key, 0)
        out.append(max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0)
    return tuple(out)  # type: ignore[return-value]


def _response_tool_name(payload: dict) -> str:
    """A response tool's name with its namespace (never its arguments)."""
    name = str(payload.get("name") or "?")
    namespace = str(payload.get("namespace") or "").strip()
    if not namespace:
        return name
    return f"{namespace}{'' if namespace.endswith('__') else '__'}{name}"


def read_lines(path: str, lines: list[bytes], state: dict) -> Iterator:
    """A rollout's new complete lines as usage records. ``state`` keeps, across reads:
    the session, the model per turn and the latest, whether records were seen, the last
    ``token_count`` and the tool calls waiting for the model call that made them."""
    st = state
    st.setdefault("models", {})
    st.setdefault("pending", [])
    for raw in lines:
        try:
            record = json.loads(raw)
        except ValueError:
            continue                        # a damaged line: the rest still count
        if not isinstance(record, dict):
            continue
        top = record.get("type")
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if top == "session_meta":
            if st.get("session") is None:
                own, root = payload.get("id"), payload.get("session_id")
                own = own if isinstance(own, str) and own else None
                root = root if isinstance(root, str) and root else None
                if own or root:
                    st["session"] = f"{root}/{own}" if root and own and root != own else (own or root)
                    st["sub"] = "/" in st["session"]
                    st["name"] = path.rsplit("/", 1)[-1]
                    yield Session(session=st["session"], name=st["name"],
                                  project=payload.get("cwd") if isinstance(payload.get("cwd"), str) else None,
                                  version=payload.get("cli_version") if isinstance(payload.get("cli_version"), str) else None)
            continue
        session = st.get("session") or path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if top == "turn_context":
            m = payload.get("model")
            if isinstance(m, str) and m:
                st["model"] = m
                if isinstance(payload.get("turn_id"), str):
                    st["models"][payload["turn_id"]] = m
            continue
        stamp = record.get("timestamp")
        at = _zoned(stamp)
        if top == "token_usage_record":
            st["records"] = True
            if at is None:
                continue
            inp, cached, out, write = _usage(payload.get("usage"))
            turn = payload.get("turn_id")
            model = (st["models"].get(turn) if isinstance(turn, str) else None) or st.get("model") or "gpt-5"
            key = payload.get("response_id")
            if not (isinstance(key, str) and key):
                key = f"token_usage_record:{stamp}:{inp}:{cached}:{out}:{write}"
            yield from _call(session, at, model, inp, cached, out, write, key, st)
            continue
        if top == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
            if at is None:
                continue
            tool_id = payload.get("call_id") or payload.get("id")
            if isinstance(tool_id, str) and tool_id:
                name = _response_tool_name(payload)
                st["pending"].append([tool_id, at, name])
                yield Tool(session=session, id=tool_id, at=at, name=name)
            continue
        if top != "event_msg":
            continue
        etype = payload.get("type")
        if etype == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict) or info == st.get("last_info"):
                continue
            st["last_info"] = info
            inp, cached, out, write = _usage(info.get("last_token_usage"))
            if st.get("records") or at is None or not (inp or out):
                continue
            yield from _call(session, at, st.get("model") or "gpt-5", inp, cached, out, write,
                             f"token_count:{stamp}:{inp}:{cached}:{out}:{write}", st)
            continue
        if etype in _TOOL_ENDS or etype == "mcp_tool_call_end":
            yield from _tool_end(session, at, etype, payload)
            continue
        if etype == "user_message":
            message, item_id = payload.get("message"), None
        elif etype == "item_completed" and isinstance(payload.get("item"), dict) \
                and payload["item"].get("type") == "UserMessage":
            message, item_id = payload["item"].get("content"), payload["item"].get("id")
        else:
            continue
        if at is None or not _is_genuine_user(message):
            continue
        text = _user_text(message)
        if not st.get("titled") and not st.get("sub"):
            st["titled"] = True
            yield Session(session=session, title=_title(text))
        if not (isinstance(item_id, str) and item_id):
            item_id = f"user_message:{stamp}:{hashlib.sha256(text.encode()).hexdigest()[:16]}"
        yield Prompt(session=session, at=at, id=item_id)


def _call(session: str, at: str, model: str, inp: int, cached: int, out: int, write: int, key: str,
          st: dict) -> Iterator:
    fresh = inp - cached if inp >= cached else inp
    yield Call(session=session, at=at, model=model, fresh=fresh, output=out, cache_read=cached,
               cache_write=write, id=key)
    for tool_id, tool_at, name in st["pending"]:      # the tool calls this model call made
        yield Tool(session=session, id=tool_id, at=tool_at, name=name, call=key)
    st["pending"] = []


def _tool_end(session: str, at: Optional[str], etype: str, payload: dict) -> Iterator:
    tool_id = payload.get("call_id")
    if at is None or not (isinstance(tool_id, str) and tool_id):
        return
    if etype == "mcp_tool_call_end":
        inv = payload.get("invocation") if isinstance(payload.get("invocation"), dict) else {}
        name = f"mcp__{inv.get('server') or 'unknown'}__{inv.get('tool') or 'unknown'}"
        failed = isinstance(payload.get("result"), dict) and "Err" in payload["result"]
    else:
        name = _TOOL_ENDS[etype]
        failed = (etype == "exec_command_end" and payload.get("exit_code") not in (None, 0)) or \
                 (etype == "patch_apply_end" and payload.get("success") is False)
    yield Tool(session=session, id=tool_id, at=at, name=name)
    if failed:
        yield ToolResult(session=session, id=tool_id, error=True)


def price(call: Call) -> Optional[float]:
    return estimate(PRICING, call, call.model)
