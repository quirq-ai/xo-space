"""The command line of one agy process (storm ch 04 §1): print mode's
(``argv``) or ACP's (``acp_argv``).

``agy --input-format stream-json --output-format stream-json
--disable-slash-commands [--model] [--effort] [--mode] [--conversation]
[--add-dir …] [--json-schema] --print=``: one turn per stdin line.
``--print`` must be given an (empty) value, or it swallows the next flag.
Slash commands are off: a message that starts with one of agy's own
(``/model x``, ``/plugin …``) would otherwise be run by agy, not read by the
model; ``/model x`` ends the process, ``/plugin`` acts on the person's agy
setup (seen live). The model still uses skills on its own. Auto and Skip
select agy's native settings. Prompts go over stdin.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from services.cowork_agent.adapters.contract import SessionSpec

EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: The contract's modes.
MODES = ("ask", "accept_edits", "plan", "deny_unasked", "auto", "auto_reviewed", "bypass")
#: Modes in which a coordinator's workers would act unasked: refused for one.
COORDINATOR_REFUSED = frozenset({"accept_edits", "auto", "auto_reviewed", "bypass"})


def argv(binary: str, spec: SessionSpec, *, mode: str, resume: str | None, model: str | None,
         effort: str | None, schema_file: str | None = None,
         aliases: Mapping[str, str | None] | None = None, default_effort: str | None = None) -> list[str]:
    out = [binary, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands"]
    aliases = aliases or {}
    level = effort or (default_effort if model not in aliases else None)     # a base model alone: its default level
    alias = next((i for i, lv in aliases.items() if level and lv == level), None)
    if alias:
        model, effort = alias, None      # agy's own id for this model at this level
    if model:
        out += ["--model", model]
    if effort:
        out += ["--effort", effort]
    if mode == "plan":
        out += ["--mode", "plan"]
    elif mode in ("auto", "auto_reviewed"):
        out += ["--mode", "auto"]
    elif mode == "bypass":
        out.append("--dangerously-skip-permissions")
    if resume:
        out += ["--conversation", resume]
    for folder in spec.add_dirs:
        out += ["--add-dir", folder]
    if schema_file:
        out += ["--json-schema", schema_file]
    out.append("--print=")
    return out


def acp_argv(binary: str, spec: SessionSpec) -> list[str]:
    """``agy acp``: the Agent Client Protocol over stdio, one long-lived
    process per session. Model, effort and mode are set over the protocol;
    the conversation is chosen by ``session/new`` or ``session/load``."""
    out = [binary, "acp"]
    if spec.permissions.mode == "bypass":
        out.append("--dangerously-skip-permissions")
    for folder in spec.add_dirs:
        out += ["--add-dir", folder]
    return out


def user_line(text: str) -> bytes:
    """One turn's stdin line. agy takes only text blocks."""
    return (json.dumps({"event": "user", "message": {"content": text}}) + "\n").encode()


def schema_text(schema: Mapping[str, Any] | None) -> str | None:
    return json.dumps(schema) if schema is not None else None
