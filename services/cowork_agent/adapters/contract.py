"""The runtime contract: the one interface storm's core runs any session through.

A coordinator, a thread, a plain chat, a oneshot and a scheduled job are the
same thing: one agent-CLI session with its own configuration. Core describes
what a session needs as a ``SessionSpec``; each agent's runtime
(``adapters/<agent>/runtime/``) runs it on its CLI, reports events, and calls
back into core through ``Host``. A new surface is a new spec, never an adapter
change; a new CLI capability is a new field here. Core never learns a CLI's
flags, wire format or tool names. Design: storm ch 01 (with its §9A
amendments); decisions §0.67, §0.70, §0.71, §0.80, §0.83.

Rules for this module (ch 01 §2):

* Stdlib only, pure data: frozen dataclasses and ``typing.Protocol``s, no I/O
  and nothing from core or any agent. Every type converts to JSON with
  ``dataclasses.asdict``, so a runtime could later run out of process.
* After ``Runtime.open``, failures are events (``Error``,
  ``TurnFinished(status="failed")``), never exceptions mid-stream.
  ``RuntimeFailure`` is raised only from ``check``, ``open``, ``send``,
  ``describe`` and ``read_usage``.
* Processes start only through ``Host.launcher``; a prompt goes over stdin or
  the protocol, never argv.
* Versioning is additive (``major.minor``): a new optional field, event or
  method bumps the minor; a runtime built for an older minor reports the new
  features as ``ignored``. 1.1 added an account's paid-usage facts
  (``PaidUsage``, on ``RateLimit`` and ``UsageSnapshot``), the account and
  source of a ``UsageSnapshot``, a turn's own cost beside the session's
  running total (``TokenUsage``), ``UsageReader``, and a ``UsageWindow``
  status of None where the vendor didn't say. 1.2 added the feature list's
  ``context.replace_at`` (``FeatureSupport``). 1.5 added
  ``SessionSpec.replaced_when_full``.
* Unknown CLI data is reported, never dropped: an unknown tool is
  ``ToolKind`` ``other``, an unknown sub-agent kind is ``RunKind`` ``other``,
  unexpected wire data is a ``Notice``.
* Complete: every mode each CLI offers can be expressed, ``bypass`` included.
  Which ones XO uses is decided by core's presets and policy, not here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, AsyncIterator, ClassVar, Iterable, Literal, Mapping, Protocol, Sequence

CONTRACT_VERSION = "1.5"

#: An effort is the CLI's own id for it (``EffortOption.id``); only the catalog says which a model takes.
Effort = str
#: The shape of an effort id where text enters (personas, jobs, the API edge); the catalog checks the id itself.
EFFORT_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]*$"
EFFORT_ID_MAX = 32


def effort_id_ok(eid: object) -> bool:
    return isinstance(eid, str) and len(eid) <= EFFORT_ID_MAX and re.fullmatch(EFFORT_ID_PATTERN, eid) is not None


def merged_efforts(lists: Iterable[Iterable[str]]) -> tuple[str, ...]:
    """Keep every CLI ordering, placing newly introduced levels first when tied."""
    before: dict[str, set[str]] = {}
    for ids in lists:
        previous = None
        for eid in ids:
            parents = before.setdefault(eid, set())
            if previous is not None and previous != eid:
                parents.add(previous)
            previous = eid
    out = []
    while before:
        # Contradictory lists have no valid order. Break a cycle in first-seen order.
        ready = next((eid for eid in reversed(before) if before[eid].isdisjoint(before)), next(iter(before)))
        out.append(ready)
        del before[ready]
    return tuple(out)


#: A neutral tool name, never a CLI's own: "read" "search" "list" "edit"
#: "create" "delete" "shell" "shell:<exact command prefix>" "web_fetch"
#: "web_search" "subagents" "ask_user" "plan" "worktree" "schedule"
#: "mcp:<server>/<tool|*>", and "native:<CLI tool name>" as a reported escape
#: hatch.
ToolRef = str

PermissionMode = Literal["ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"]
REVIEWED_BY_HOST = frozenset({"ask", "accept_edits", "plan", "deny_unasked"})
SandboxLevel = Literal["none", "read_only", "workspace_write", "full_access"]

ToolKind = Literal["create_file", "edit_file", "delete_file", "read", "search", "list", "command",
                   "web_fetch", "web_search", "mcp", "subagent", "plan", "ask", "other"]
RunKind = Literal["subagent", "worker", "teammate", "workflow_agent", "remote_agent",
                  "background_command", "monitor", "review", "internal", "other"]

SupportLevel = Literal["native", "emulated", "ignored", "refused"]
EnforcedBy = Literal["cli", "hook", "host", "prompt", "none"]

FailureCode = Literal["unsupported", "cli_missing", "cli_too_old", "auth_required", "rate_limited",
                      "overage_blocked", "spec_refused", "session_not_found", "process_died",
                      "protocol", "timeout", "credentials_changed"]


# ── SessionSpec: what a session needs, as intent (ch 01 §3) ─────────────────


@dataclass(frozen=True, kw_only=True)
class SystemPrompt:
    """Role text from core only; project instructions are never injected
    (the CLIs load the project's own AGENTS.md)."""

    text: str
    mode: Literal["append", "replace"] = "append"


@dataclass(frozen=True, kw_only=True)
class ToolPolicy:
    preset: Literal["none", "read_only", "standard", "all"] = "standard"
    allow: tuple[ToolRef, ...] = ()   # runs without asking
    ask: tuple[ToolRef, ...] = ()     # always goes to Host.decide_permission
    deny: tuple[ToolRef, ...] = ()    # never; beats allow and ask


@dataclass(frozen=True, kw_only=True)
class PermissionPolicy:
    """``auto``: the CLI's own Auto decides; only the CLI's own requests reach the host.
    ``bypass``: the CLI's own skip."""

    mode: PermissionMode = "ask"
    sandbox: SandboxLevel | None = None   # None = the CLI's default
    network: bool | None = None
    writable_roots: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class CliLimits:
    """The CLI's own limits. Complete but unused: XO sets none (§0.17)."""

    max_usd: float | None = None
    max_turns: int | None = None
    max_subagents: int | None = None
    max_depth: int | None = None


@dataclass(frozen=True, kw_only=True)
class McpServer:
    name: str
    transport: Literal["stdio", "http"]
    command: tuple[str, ...] = ()        # stdio
    url: str | None = None               # http
    env: Mapping[str, str] = field(default_factory=dict)   # secrets travel here, never in argv or the URL
    bearer_env: str | None = None        # the name of an env var holding the bearer token
    auto_approve: bool = False           # its tools need no permission
    terminal_tools: tuple[str, ...] = ()  # a successful call ends the turn


@dataclass(frozen=True, kw_only=True)
class HostTool:
    """A tool core implements; the agent waits for ``Host.call_tool``."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True, kw_only=True)
class AgentDef:
    """A sub-agent definition the session may spawn."""

    description: str
    prompt: str
    tools: ToolPolicy | None = None
    model: str | None = None


@dataclass(frozen=True, kw_only=True)
class SessionSpec:
    # where
    cwd: str
    add_dirs: tuple[str, ...] = ()
    # which model
    model: str | None = None              # a real id from Runtime.models(); None = the CLI's default
    effort: Effort | None = None
    # what it is told
    system_prompt: SystemPrompt | None = None
    # what it may do
    tools: ToolPolicy = field(default_factory=ToolPolicy)
    permissions: PermissionPolicy = field(default_factory=PermissionPolicy)
    orchestration: Literal["none", "coordinator"] = "none"
    # what it can reach
    mcp_servers: tuple[McpServer, ...] = ()
    host_tools: tuple[HostTool, ...] = ()
    agents: Mapping[str, AgentDef] = field(default_factory=dict)
    isolation: Literal["isolated", "user"] = "user"
    # its life
    resume: str | None = None             # native session id
    fork: bool = False
    fork_at: str | None = None            # native message or turn id
    persist: bool = True                  # False = ephemeral (no transcript)
    replaced_when_full: bool = False      # core replaces it at context.replace_at: the CLI compacts well past that
    # output and detail
    output_schema: Mapping[str, Any] | None = None
    runs_detail: Literal["lifecycle", "steps", "text"] = "steps"
    thinking: Literal["off", "summary"] = "summary"
    # the CLI's own controls; no preset sets these
    limits: CliLimits = field(default_factory=CliLimits)
    # plumbing
    env: Mapping[str, str] = field(default_factory=dict)          # on top of the runtime's env whitelist
    extensions: Mapping[str, Any] = field(default_factory=dict)   # "<cli>.<key>": escape hatch, always reported
    strict: bool = False                  # refuse instead of emulate or ignore
    debug_raw: bool = False               # attach the CLI's raw payload to events


@dataclass(frozen=True, kw_only=True)
class UserInput:
    text: str
    images: tuple[str, ...] = ()          # file paths
    context: str | None = None            # hidden per-turn context (envelopes, wake reasons), not the person's words
    origin: Literal["person", "wake", "system"] = "person"


# ── What check() and features() report (ch 01 §4.8, §6) ────────────────────


@dataclass(frozen=True, kw_only=True)
class SupportItem:
    feature: str          # "system_prompt", "tools.deny", "permissions.mode", "orchestration", "interrupt", …
    support: SupportLevel
    mechanism: str        # "--append-system-prompt-file", "--settings permissions.ask", …
    enforced_by: EnforcedBy
    note: str = ""


_WEAKNESS = {"native": 0, "emulated": 1, "ignored": 2, "refused": 3}


@dataclass(frozen=True, kw_only=True)
class SupportReport:
    items: tuple[SupportItem, ...]

    def weakest(self, feature: str) -> SupportItem | None:
        """The least supported item for ``feature`` (refused < ignored <
        emulated < native), or None when the report doesn't mention it."""
        matching = [i for i in self.items if i.feature == feature]
        return max(matching, key=lambda i: _WEAKNESS[i.support], default=None)


@dataclass(frozen=True, kw_only=True)
class FeatureSupport:
    """One entry of a runtime's feature list. ``support`` is None for an
    entry that only lists values: ``project_config_paths``, the files in a
    checkout that make the CLI run code on its own, and
    ``main_checkout_config_paths``, the ones it reads in the project's main
    checkout while it runs in one of its worktrees (both watched by storm's
    integrity check, ch 16 §2.1); and ``auth_env``, the variables that carry
    the CLI's credentials, whose values storm redacts from what it stores.

    ``context.replace_at`` (1.2) is the context size at which a coordinator
    on this runtime is replaced, below where its CLI compacts a context on
    its own: ``native`` with one ``"window:tokens:basis"`` value per window
    its turns report (``TokenUsage.context_window``), or a ``"*:<n>%:basis"``
    value, that share of any window it doesn't list, ``basis`` being
    ``measured`` (compactions seen in the CLI's transcripts on that window)
    or ``inferred`` (none seen there yet); ``unsupported`` where it isn't
    known. A window it doesn't list, with no ``*`` value, has no point."""

    support: Literal["native", "emulated", "unsupported"] | None = None
    note: str = ""
    behaviour: str | None = None          # send_while_running: "steered" | "queued";
                                          # interrupt: "stops_runs" when it also ends live sub-agents
    values: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class FeatureList:
    """Everything one runtime offers, served to the UI so it can build itself
    before a session starts. A feature the CLI lacks is listed as
    unsupported, never left out. Not ``capabilities.json``, which feeds xo.json
    and stays as it is."""

    agent: str
    cli_version: str | None
    contract_version: str
    features: Mapping[str, FeatureSupport]


@dataclass(frozen=True, kw_only=True)
class RuntimeInfo:
    """``describe()``: the CLI found, its login, its own built-in limits, and
    the results of model-free probes."""

    cli_path: str | None
    cli_version: str | None
    logged_in: bool
    account: str | None = None            # an account label, never a credential
    via_api_key: bool = False             # by an API key or cloud credentials (billed per use)
    limits: Mapping[str, Any] = field(default_factory=dict)
    probes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class EffortOption:
    id: str
    label: str
    description: str | None = None

    @staticmethod
    def plain(*ids: str) -> tuple[EffortOption, ...]:
        return tuple(EffortOption(id=i, label=i) for i in ids)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EffortOption:
        """An option as ``dataclasses.asdict`` wrote it."""
        return cls(id=raw["id"], label=raw["label"], description=raw.get("description"))


@dataclass(frozen=True, kw_only=True)
class ModelInfo:
    id: str
    name: str | None = None
    effort_options: tuple[EffortOption, ...] = ()   # lowest to highest, in the CLI's own order (each adapter puts it so)
    efforts: tuple[str, ...] = field(init=False)   # derived from effort_options (HTTP rows only)
    default_effort: Effort | None = None
    context_window: int | None = None
    is_default: bool = False
    takes_effort: bool = True             # False: the model has no effort setting; it takes only the efforts it lists
    family: str | None = None             # the family of models the runtime puts this one in (None: none)
    family_default: bool = False          # the model the runtime names for its family: exactly one per family
    description: str | None = None        # what the runtime says the model is for, in a sentence
    # Each alias uniquely identifies a model and an optional implied effort.
    aliases: Mapping[str, str | None] = field(default_factory=dict)
    cli_choice: bool = False              # the row is the CLI's own choice of model
    source: str | None = None             # who serves the model, when it runs locally (a model server's title)

    def __post_init__(self) -> None:
        object.__setattr__(self, "efforts", tuple(o.id for o in self.effort_options))

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ModelInfo:
        """A model as ``dataclasses.asdict`` wrote it (``efforts`` is derived, so it's not read)."""
        names = {f.name for f in fields(cls) if f.init} - {"effort_options", "aliases"}
        return cls(**{k: v for k, v in raw.items() if k in names},
                   effort_options=tuple(EffortOption.from_dict(o) for o in raw.get("effort_options") or ()),
                   aliases=dict(raw.get("aliases") or {}))


@dataclass(frozen=True, kw_only=True)
class UsageWindow:
    name: str                             # "five_hour", "weekly", …
    status: Literal["ok", "warning", "limited"] | None = "ok"   # None (1.1): the vendor didn't say
    utilization: float | None = None      # 0..1
    resets_at: str | None = None          # UTC, ending in Z


@dataclass(frozen=True, kw_only=True)
class PaidUsage:
    """Whether an account can spend beyond its plan (paid extra usage, the
    vendor's credits), as the vendor says it (1.1). Each field is None when
    the vendor didn't say: an unknown is never a no."""

    possible: bool | None = None          # it can move onto paid usage now
    in_use: bool | None = None            # it is on paid usage now
    credits: float | None = None          # its balance, in the vendor's unit, when the vendor reports one
    status: str | None = None             # the vendor's own word for it ("allowed", "rejected", …)
    disabled_reason: str | None = None    # why it can't, in the vendor's words ("org_level_disabled", …)


@dataclass(frozen=True, kw_only=True)
class UsageSnapshot:
    windows: tuple[UsageWindow, ...] = ()
    plan: str | None = None
    overage: bool = False                 # paid usage beyond the plan is in use
    updated_at: str | None = None
    account: str | None = None            # 1.1: whose usage this is (``RuntimeInfo.account``)
    paid: PaidUsage | None = None         # 1.1
    source: Literal["reported", "measured"] = "reported"   # 1.1: what the CLI's turns last reported, or read
                                                           # from the vendor just now (``UsageReader``)


@dataclass(frozen=True, kw_only=True)
class SessionInfo:
    native_id: str
    cwd: str | None = None
    title: str | None = None
    updated_at: str | None = None


TranscriptItemType = Literal["input", "text", "thinking", "tool_call", "tool_result", "error", "other"]


@dataclass(frozen=True, kw_only=True)
class TranscriptItem:
    """One step of a transcript, in the same neutral terms whichever CLI
    kept it (§0.110): enough to show a run's steps the way the presenter
    shows a turn (ch 09 §2), and nothing in a CLI's own format. Each type
    uses only its own fields; the rest keep their defaults:

    * ``input``: a message to the agent (a run's prompt from its parent, or
      a message its parent or a peer sent it while it ran; a person's
      message to a session): ``text``.
    * ``text``: the agent's own words: ``text``. Whether they are narration
      or the answer is the reader's call, by what follows them.
    * ``thinking``: ``text`` (empty when the CLI keeps none), ``steps`` (one
      line each), ``duration_ms``.
    * ``tool_call``: ``call_id``, ``tool``, ``kind``, ``title``, ``target``,
      as ``ToolStarted`` has them; a call of kind ``plan`` also its ``plan``.
    * ``tool_result``: ``call_id``, ``status``, ``text`` (the output as
      text); ``bytes`` and ``truncated`` when the CLI kept less than the
      whole output. Core cuts ``text`` to its own limit and fills both.
    * ``error``: a failure the CLI recorded in place of the agent's words
      (the model's API refused or failed): ``text``.
    * ``other``: a step none of these fit, reported rather than dropped:
      ``text`` is the CLI's own name for it."""

    id: str                               # the same step has the same id on every read
    type: TranscriptItemType
    ts: str | None = None                 # UTC, whole seconds, ending in Z; None when the CLI kept no time
    text: str = ""
    steps: tuple[str, ...] = ()
    duration_ms: int | None = None
    call_id: str | None = None
    tool: str | None = None               # the CLI's own name, for display
    kind: ToolKind | None = None
    title: str | None = None
    target: str | None = None
    plan: tuple[PlanItem, ...] = ()
    status: Literal["ok", "error", "denied", "cancelled"] | None = None
    bytes: int | None = None              # the whole output's size in UTF-8 bytes; None: ``text`` is all of it
    truncated: bool = False               # ``text`` is less than the whole output


@dataclass(frozen=True, kw_only=True)
class TranscriptPage:
    """A page read from where the CLI keeps a transcript, oldest first;
    ``next`` is the cursor for the following page, None at the end."""

    items: tuple[TranscriptItem, ...]
    next: str | None = None


# ── Host callbacks (ch 01 §4.5) ──────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class PermissionRequest:
    request_id: str
    run: str | None                       # the sub-agent asking; None = the root agent
    call_id: str | None
    tool: str                             # the CLI's own tool name, for display only
    kind: ToolKind
    summary: str                          # one human line built by the runtime: "run `git push origin main`"
    input: Mapping[str, Any]
    cwd: str | None
    # The neutral form of what is asked, filled by the runtime so core's policy
    # never reads a CLI's own input keys (storm ch 15 §2.1):
    paths: tuple[str, ...] = ()           # files the action reads or writes
    command: str | None = None            # kind "command": the command line as the CLI would run it
    url: str | None = None                # kind "web_fetch": the URL; "web_search": the query
    mcp: tuple[str, str] | None = None    # kind "mcp": (server, tool)
    plan: str | None = None               # kind "plan": the plan the agent asks to go ahead with, as it wrote it
    # What else defines the action, as a digest of the CLI's input without its
    # display-only fields (a command's description): a write's content, an
    # edit's change, an MCP call's or a sub-agent's arguments. Core's one-time
    # grants bind to the neutral fields plus this, so the CLI retrying the same
    # action with a new description still matches, and other arguments don't.
    # A runtime fills it for every write and edit (``create_file``,
    # ``edit_file``); if it doesn't, core hashes the raw input instead (safe,
    # but a reworded retry asks again).
    content_sha256: str | None = None
    run_title: str | None = None          # the asking sub-agent's title, so its ask can name it (ch 14 §6)
    # The agent's own words, display text only (they never lower a tier):
    description: str | None = None        # what the action does, in plain words (a command's description)
    reason: str | None = None             # why the agent asks (codex's reason)
    scopes: tuple[Literal["once", "session", "rule"], ...] = ("once",)
    rule_suggestions: tuple[str, ...] = ()  # opaque; echoed back for "rule"


@dataclass(frozen=True, kw_only=True)
class PermissionDecision:
    allow: bool
    scope: Literal["once", "session", "rule"] = "once"
    message: str | None = None            # shown to the agent on deny
    updated_input: Mapping[str, Any] | None = None
    stop_turn: bool = False               # deny and interrupt


@dataclass(frozen=True, kw_only=True)
class Question:
    """A CLI's native question to the person; each question maps id, header, question, options, multi, secret."""

    request_id: str
    run: str | None
    questions: tuple[Mapping[str, Any], ...]
    run_title: str | None = None          # the asking sub-agent's title (ch 14 §6)


@dataclass(frozen=True, kw_only=True)
class ToolResult:
    """What a host tool returns to the agent."""

    content: str
    is_error: bool = False
    structured: Mapping[str, Any] | None = None


# ── Sub-agents and accounting (ch 01 §5.5; ch 14) ───────────────────────────


@dataclass(frozen=True, kw_only=True)
class RunInfo:
    run_id: str                # claude task_id, codex child thread id, agy conversation_id
    parent_run_id: str | None
    spawn_call_id: str | None  # the parent's tool call that spawned it
    kind: RunKind
    agent_type: str | None     # "Explore", "worker", a custom agent, a codex role, an agy type
    title: str                 # one line, at most 80 characters, built by the runtime
    background: bool
    depth: int                 # 1 = spawned by the root agent
    model: str | None = None
    hidden: bool = False       # internal runs (compaction, memory)


@dataclass(frozen=True, kw_only=True)
class RunState:
    run_id: str
    state: Literal["running", "waiting", "finished", "failed", "stopped"]


@dataclass(frozen=True, kw_only=True)
class TokenUsage:
    """A turn's or run's tokens, sub-agents' included; ``cost_usd`` is this turn's own spend, never a running total."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    cost_usd: float | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    session_cost_usd: float | None = None
    #: The part of the tokens above that the turn's sub-agents used, where the
    #: runtime counts them (they are included in the fields above).
    subagents: TokenUsage | None = None


@dataclass(frozen=True, kw_only=True)
class PlanItem:
    text: str
    state: Literal["todo", "doing", "done"]


# ── Events (ch 01 §5) ────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class Event:
    """The envelope every event carries. ``durable`` events record something
    that must survive a restart; ephemeral ones are live display only, and a
    reconnect gets a snapshot instead. The engine decides what to store."""

    durable: ClassVar[bool] = True

    session: str                          # our session id
    ts: str                               # UTC, ending in Z
    seq: int                              # per-session order, set by the runtime
    native_id: str | None = None          # the CLI's own session id
    turn_id: str | None = None
    run: str | None = None                # the sub-agent it came from, or (run events) is about; None = root
    raw: Mapping[str, Any] | None = None  # the CLI's payload, only with spec.debug_raw


@dataclass(frozen=True, kw_only=True)
class SessionStarted(Event):
    model: str | None
    cwd: str
    cli_version: str | None


@dataclass(frozen=True, kw_only=True)
class TurnStarted(Event):
    # injected: a turn the CLI woke itself (claude, when a background worker finishes)
    origin: Literal["person", "wake", "system", "injected"]


@dataclass(frozen=True, kw_only=True)
class TurnFinished(Event):
    """One per CLI result: one input can give several."""

    status: Literal["completed", "interrupted", "failed", "refused"]
    text: str | None = None
    structured: Any = None
    error: str | None = None
    usage: TokenUsage | None = None


@dataclass(frozen=True, kw_only=True)
class SessionIdle(Event):
    """The CLI has nothing left to do for its input. A runtime must emit it
    then, after the input's last ``TurnFinished`` (one input can give
    several: a background worker's end can wake the CLI's own turn), and
    not before. Until it comes the input is open and the session is busy:
    no idle release, no new input, no reply gate. An input whose process
    ends without it ends with the process. The conformance suite checks
    every runtime sends it."""

    durable: ClassVar[bool] = False


@dataclass(frozen=True, kw_only=True)
class SessionClosed(Event):
    reason: str
    exit_code: int | None = None


@dataclass(frozen=True, kw_only=True)
class TextDelta(Event):
    durable: ClassVar[bool] = False
    block_id: str
    delta: str


@dataclass(frozen=True, kw_only=True)
class TextDone(Event):
    block_id: str
    text: str


@dataclass(frozen=True, kw_only=True)
class ThinkingDelta(Event):
    durable: ClassVar[bool] = False
    block_id: str
    delta: str
    step_title: str | None = None


@dataclass(frozen=True, kw_only=True)
class ThinkingDone(Event):
    block_id: str
    duration_ms: int | None
    steps: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ToolStarted(Event):
    call_id: str
    tool: str                             # the CLI's own name, for display
    kind: ToolKind
    title: str                            # a plain-language line
    target: str | None                    # the path, command, URL or query
    input: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class ToolInputDelta(Event):
    """A file being written grows: "Writing `app.py` · 3.4 KB"."""

    durable: ClassVar[bool] = False
    call_id: str
    bytes_so_far: int


@dataclass(frozen=True, kw_only=True)
class ToolOutputDelta(Event):
    durable: ClassVar[bool] = False
    call_id: str
    delta: str


def streamed_id(event: Event) -> str | None:
    """The block or call an event is of, for the kinds that can stream before they are recorded."""
    if isinstance(event, (TextDelta, TextDone, ThinkingDelta, ThinkingDone)):
        return event.block_id
    return event.call_id if isinstance(event, (ToolInputDelta, ToolStarted)) else None


@dataclass(frozen=True, kw_only=True)
class ToolFinished(Event):
    call_id: str
    status: Literal["ok", "error", "denied", "cancelled"]
    summary: str | None = None
    diff_stat: tuple[int, int] | None = None   # lines added, removed
    size: int | None = None                    # bytes of the file written


@dataclass(frozen=True, kw_only=True)
class PlanUpdated(Event):
    items: tuple[PlanItem, ...]


@dataclass(frozen=True, kw_only=True)
class PermissionRequested(Event):
    request: PermissionRequest


@dataclass(frozen=True, kw_only=True)
class PermissionResolved(Event):
    request_id: str
    decision: PermissionDecision


@dataclass(frozen=True, kw_only=True)
class QuestionAsked(Event):
    question: Question


@dataclass(frozen=True, kw_only=True)
class QuestionAnswered(Event):
    request_id: str
    answer: Mapping[str, Any]


@dataclass(frozen=True, kw_only=True)
class RunStarted(Event):
    info: RunInfo


@dataclass(frozen=True, kw_only=True)
class RunProgress(Event):
    """A run's numbers so far. ``background`` True: the run, started as
    part of its turn, now runs in the background (a CLI moves a foreground
    shell there at its timeout), so it outlives the turn and an interrupt
    may stop it; None: no change. The numbers are the run's latest.

    Ephemeral, except ``background`` True, which drives a stored row (the
    run's, read as ``background`` by the routes) and what a ``now`` must
    confirm (§0.68): a runtime must send it when a run moves to the
    background, and never drop it or coalesce it away. A run never said to
    be in the background stays its turn's own."""

    durable: ClassVar[bool] = False
    tokens: int
    tool_calls: int
    duration_ms: int
    last_tool: str | None = None
    summary: str | None = None
    background: bool | None = None


@dataclass(frozen=True, kw_only=True)
class RunFinished(Event):
    status: Literal["completed", "failed", "stopped"]
    summary: str | None = None
    usage: TokenUsage | None = None


@dataclass(frozen=True, kw_only=True)
class RunSnapshot(Event):
    """The full live set, the truth to reconcile against."""

    durable: ClassVar[bool] = False
    live: tuple[RunState, ...]


@dataclass(frozen=True, kw_only=True)
class Usage(Event):
    """The root agent's tokens for its turn (``turn_id``) so far: each one
    replaces the last, never adds to it. ``context_tokens`` is the size of
    the context now. A sub-agent's tokens go in its run's events
    (``RunProgress.tokens``, ``RunFinished.usage``), never here."""

    usage: TokenUsage


@dataclass(frozen=True, kw_only=True)
class RateLimit(Event):
    """One usage window's state, as a call saw it: a CLI that reports several
    windows at once sends one per window. ``overage`` is the vendor's word
    that paid usage is in use for it; ``paid`` (1.1) is what the account
    can do beyond its plan, the same on each window's event."""

    status: Literal["ok", "warning", "limited"]
    window: str | None = None
    resets_at: str | None = None
    utilization: float | None = None
    overage: bool = False
    paid: PaidUsage | None = None


@dataclass(frozen=True, kw_only=True)
class Notice(Event):
    """Retries, a model fallback, a restart for update(), unknown wire data."""

    code: str
    message: str


@dataclass(frozen=True, kw_only=True)
class Error(Event):
    code: str
    message: str
    retryable: bool = False
    fatal: bool = False


#: Every event type by name: the ``type`` an event carries once serialised.
EVENT_TYPES: Mapping[str, type[Event]] = {cls.__name__: cls for cls in (
    SessionStarted, TurnStarted, TurnFinished, SessionIdle, SessionClosed,
    TextDelta, TextDone, ThinkingDelta, ThinkingDone,
    ToolStarted, ToolInputDelta, ToolOutputDelta, ToolFinished, PlanUpdated,
    PermissionRequested, PermissionResolved, QuestionAsked, QuestionAnswered,
    RunStarted, RunProgress, RunFinished, RunSnapshot,
    Usage, RateLimit, Notice, Error,
)}


# ── Oneshot (ch 01 §4.7): capability ``adapters/<agent>/oneshot_prompt.py`` ──


@dataclass(frozen=True, kw_only=True)
class OneshotRequest:
    prompt: str                           # over stdin, never argv
    model: str | None = None
    effort: Effort | None = None
    output_schema: Mapping[str, Any] | None = None
    timeout_s: float = 300


@dataclass(frozen=True, kw_only=True)
class OneshotResult:
    text: str | None
    structured: Any = None
    usage: TokenUsage | None = None


# ── Errors (ch 01 §7) ────────────────────────────────────────────────────────


class RuntimeFailure(Exception):
    """A runtime refusing or failing before or between turns. Not a core
    ServiceError, because this module imports nothing from core; core maps it
    at its edge (``unsupported`` becomes 501)."""

    def __init__(self, code: FailureCode, message: str, *, retryable: bool = False,
                 retry_at: datetime | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.retry_at = retry_at


class SpecRefused(RuntimeFailure):
    """``check()`` refusing a spec: a safety field enforced only by the
    prompt or by nothing, or anything emulated or ignored under ``strict``."""

    def __init__(self, message: str, report: SupportReport) -> None:
        super().__init__("spec_refused", message)
        self.report = report


# ── Protocols (ch 01 §4) ─────────────────────────────────────────────────────


class ProcessHandle(Protocol):
    pid: int

    async def write(self, data: bytes) -> None: ...
    async def close_stdin(self) -> None: ...             # end of input, for a CLI that reads stdin to its end
    def lines(self) -> AsyncIterator[bytes]: ...         # stdout, one line at a time, up to 64 MiB
    def stderr(self) -> AsyncIterator[bytes]: ...
    async def wait(self) -> int: ...
    async def terminate(self, grace_s: float) -> int: ...   # SIGTERM, then SIGKILL of the whole group
    async def signal(self, sig: int) -> None: ...


class Launcher(Protocol):
    async def spawn(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str],
                    label: str) -> ProcessHandle: ...


class Host(Protocol):
    """Implemented by core. Every call may wait as long as the person needs;
    how long, and parking, are the engine's decisions. If a call raises, the
    runtime denies with "host error"."""

    launcher: Launcher

    async def decide_permission(self, req: PermissionRequest) -> PermissionDecision: ...
    async def answer_question(self, q: Question) -> Mapping[str, Any]: ...
    async def call_tool(self, call_id: str, name: str, args: Mapping[str, Any]) -> ToolResult: ...


class Session(Protocol):
    id: str                               # ours
    native_id: str                        # the CLI's own id, known at open
    report: SupportReport
    state: Literal["starting", "idle", "running", "waiting_host", "closing", "closed", "failed"]

    def events(self) -> AsyncIterator[Event]: ...     # one consumer; never raises; ends after SessionClosed
    async def send(self, msg: UserInput) -> str: ...  # turn id; queued or steered while a turn runs
    async def interrupt(self, grace_s: float = 10) -> None: ...
    def running(self) -> tuple[str | None, str | None]: ...   # the model and effort the CLI runs now; None is its own
    async def update(self, *, model: str | None = None, effort: Effort | None = None) -> SupportReport: ...
    async def stop_run(self, run_id: str) -> None: ...
    async def send_to_run(self, run_id: str, msg: UserInput) -> None: ...   # no route uses it this release (§0.82)
    async def close(self, grace_s: float = 5) -> None: ...   # kills the process tree; idempotent


class Runtime(Protocol):
    """Loaded with ``load_capability("runtime", agent=...)``."""

    name: str
    contract_version: str

    async def describe(self) -> RuntimeInfo: ...
    def check(self, spec: SessionSpec) -> SupportReport: ...   # pure; raises SpecRefused
    # session_id: core's id for the session (``cse_…``); the runtime names the
    # session's own folder ``<state>/run/<session_id>/`` after it, which boot
    # recovery clears, and stamps it on every event.
    async def open(self, spec: SessionSpec, host: Host, *, session_id: str) -> Session: ...
    async def models(self) -> list[ModelInfo]: ...
    async def usage(self) -> UsageSnapshot: ...
    async def list_sessions(self, *, cwd: str | None = None, limit: int = 50) -> list[SessionInfo]: ...
    # The transcript reads: ``after`` is a page's ``next``, opaque; a cursor
    # that isn't a place in this transcript raises RuntimeFailure("protocol"),
    # and a session or run the CLI keeps no transcript of "session_not_found".
    async def read_session(self, native_id: str, *, after: str | None = None,
                           limit: int = 50) -> TranscriptPage: ...
    async def list_runs(self, native_id: str) -> list[RunInfo]: ...
    async def read_run(self, native_id: str, run_id: str, *, after: str | None = None,
                       limit: int = 50) -> TranscriptPage: ...
    def features(self) -> FeatureList: ...


class UsageReader(Protocol):
    """1.1, optional: a runtime whose feature list has ``usage_read``
    (native) reads its current account's usage fresh from the vendor. The
    read calls no model and spends nothing; a runtime that can't read
    without a model call doesn't offer it, and its usage is what its turns
    last reported (``Runtime.usage``). Raises ``RuntimeFailure`` when the
    read can't be made (``auth_required``, ``timeout``, ``protocol``)."""

    async def read_usage(self) -> UsageSnapshot: ...


class Oneshot(Protocol):
    """One tool-free completion (``oneshot_prompt``); core uses it only when ``check()`` reports native isolation."""
    # Optional background() -> (model, effort): lighter defaults for XO's own work; None leaves the CLI's default.

    def check(self) -> SupportReport: ...
    async def complete(self, req: OneshotRequest, launcher: Launcher) -> OneshotResult: ...
