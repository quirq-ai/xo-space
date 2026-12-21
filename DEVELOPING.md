# Developing xo-space

A practical guide to working in this codebase: how it's wired, where things
live, how to run and validate it, and how to add a new agent backend without
touching core code.

> New here? Read the [README](README.md) first for the product overview and API
> surface. This doc is the engineering contract.

---

## 1. The mental model: a dumb broker + pluggable agents

`xo-space` is a **broker**. Core code knows how to chat, list sessions,
report usage, and serve status, but it never knows *which* agent backend it is
talking to. Everything agent-specific is resolved at runtime from a single env
var, **`AGENT_NAME`**, and lives in two predictable places per agent.

Every request goes through this one system: `/api/chat/*` and the rest of
`/api/*`, resolved per request through the capability loader.

---

## 2. Repository layout

```
server.py                         FastAPI app: lifespan, CORS, router mounts

config/
  agents/<name>/                  per-agent declarative config:
                                    manifest.json  settings.json  capabilities.json
                                    setup.sh  agent.sh  troubleshoot.py

routers/                          broker routes only, NO agent branching
  auth/                           identity: auth.py (sign-in is services/runtime_lifecycle)
  status/                         broker status via dynamic dispatch: models.py, channels.py, providers.py
  cowork_agent/                   the /api/* frontend surface
    chat.py sessions.py agents.py config.py channels.py usage.py files.py …
    connectors/                   gdrive github onedrive vercel composio composio_mcp_proxy route modules
    bff/                          backend-for-frontend (visualizer, secrets, xo_projects,
                                    project_sharing, inbox.py, connections.py); errors.py is the
                                    shared ServiceError -> HTTPException mapping (http_error) and
                                    the strict request-body base (ForbidExtra)

services/                         Placement rule: only what is specific to running an agent lives
                                    under cowork_agent/; anything a person uses as much as the agent
                                    does (the Inbox, connections, the swarm client) is a top-level package.
  usage_sync.py  xo_manifest.py   background jobs / static xo.json builder
  storage/                        Space-level file primitives: flock (locked), atomic_write, reader
                                    (read_json, read_jsonl_tail_reverse), paths (quirq_state_dir).
                                    Moved out of the agent tree; the old cowork_agent/visualizer/
                                    {flock,atomic_write,reader} and cowork_agent/local_state import
                                    paths alias these modules in sys.modules
  timestamps.py errors.py         parse_ts, now_iso, iso (one time parser for every Space package);
  periodic.py                       ServiceError, the base of every typed service failure;
                                    run_forever, the loop under the GitHub and connections pollers
  inbox/                          the Space Inbox (a property of the Space, not of any agent): store
                                    (~/.quirq/inbox/inbox.json read/write, retention) feeders (timeline,
                                    todos, sharing, issues, connections) service (the router-facing
                                    surface); routes in routers/cowork_agent/bff/inbox.py
  connections/                    connections polling for the Inbox (a property of the Space): store
                                    (~/.quirq/connections/<toolkit>/ config, state, events)
                                    collectors (the read-only catalog per toolkit) mcp_client
                                    (McpSession: one streamable-HTTP JSON-RPC session per poll over
                                    httpx) poller (the background loop, on periodic.run_forever)
                                    service (the router-facing surface; the inbox registers a
                                    new-events listener here, never the other way round); routes in
                                    routers/cowork_agent/bff/connections.py
  swarm_api/                      THE ONE CLIENT for xo-swarm-api: _http.py (base URL, bearer,
                                    timeouts, SwarmResult) + one module per feature: auth usage
                                    project_sharing chat. Nothing else builds a swarm URL.
  doctor/                         xo-doctor: GET /api/doctor (CHECKS in run.py) and the one
                                    Move-aside action; routes in routers/cowork_agent/doctor.py
  telemetry/                      usage store <state>/usage/telemetry.db: one reader per runtime
                                    (adapters/<name>/usage/), background ingest every 30 s
  advisory/                       space advisory snapshot GET /api/advisory (accounts, windows,
                                    machine, sessions): what admission and paid usage read
  terminal/                       browser terminals (section 12)
  project_files/                  a person's file read/save/undo and worktree changes
  coworker/                       xo-coworker add-ons: GitHub PRs, finder, versions, /opt updates
  runtime_lifecycle/              install / sign-in / update per runtime, resolved by name
  upkeep/                         daily log-shape repair (Doctor's storage_shape, read-only;
                                    repair touches only engine/turns/ and inbox/activity/archive/)
  decision_models/                router providers (Sage, Jev); keys in <state>/secrets/router.env
  git_clone.py                    git clone --progress with idle timeout, never a wall-clock cut
  cowork_agent/                   what it takes to run an agent (see the placement rule above)
    adapters/                     ── THE AGENT EXTENSION SURFACE ──
      base.py loader.py cli_status.py usage_common.py   contract + shared helpers
      <name>/                     ALL agent code: adapter.py usage.py (or usage/) sessions.py chat.py
                                    routes.py paths.py models.py *_status.py store/state_db …
                                    runtime/ when it chats on storm (a package, runtime() inside)
    storm/                        session engine: store (engine/xo.db), chats, review, jobs, plain
    acp/                          ACP transport Grok Build and OpenCode use (tool guard always on)
    engine/                       broker runtime: dispatcher messages sessions_io chat_state
    registry/                     agent framework: agent_registry adapter_registry settings agent_env
    connectors/                   one package per external service: gdrive/ onedrive/ github/
                                    vercel/ composio/ + shared rclone/ engine and token_store.py
    visualizer/  xo_projects_sync/  project_template/   subsystems
    project_sharing/                 project sharing: swarm poll + git fetch/report loop (core, agent-free);
                                    state in ~/.quirq/sharing/, routes in bff/project_sharing.py
    helpers.py project_layout.py scopes.py xo_cowork_state.py skill_installer.py
    skill_inventory.py skill_sources.py skill_catalog.py providers_status_lib.py

utils/
  commands/                       THE ONE EXECUTOR for external commands (__init__.py): run/run_spec over
                                    an argv list, CommandSpec.from_json, safe_arg; never a shell (see §7);
                                    scheduler.py runs saved jobs
  local_port.py                   deterministic local port selection
```

The **only** two trees an agent author touches are `config/agents/<name>/` and
`services/cowork_agent/adapters/<name>/`. Everything else is framework.

---

## 3. How dispatch works

### 3.1 Resolving the active agent

`services/cowork_agent/registry/agent_registry.py` discovers every
`config/agents/<name>/manifest.json`. A manifest with a `boot_rank` is a
**runtime** (it ships a storm `runtime/`); one without is an **exception** with
its own gateway (OpenClaw, Hermes, Grok Bot). Two seams, the only readers of
`AGENT_NAME`, `DEFAULT_AGENT` and the Space's preferred runtime, resolve on every
call (no module may freeze them at import; `tests/test_agent_seams.py` checks):

- `default_runtime()`: what a thread runs on when nobody chose. The first
  runtime among the Space setting (the runtime policy's `default`), `AGENT_NAME`
  and `DEFAULT_AGENT`; else the first installed runtime by `boot_rank`; else
  **`claude_code`** (the deliberate safe-boot default).
- `space_agent()`: the agent that owns the Space's chat, default capabilities
  and own routes: the exception `AGENT_NAME` names (or `DEFAULT_AGENT`, when
  `AGENT_NAME` is unset), else `default_runtime()`. A name matching no manifest
  raises.

`get_active_agent()` returns `space_agent()`'s `AgentManifest`; `runtimes()`
lists the runtimes by `boot_rank`; `all_agents()` returns every manifest.

### 3.2 The capability loader: the one seam

Everything agent-specific is reached through **one** function:

```python
from services.cowork_agent.adapters.loader import load_capability, try_load_capability

mod = load_capability("usage")            # imports adapters/<active>/usage.py (raises if missing)
mod = try_load_capability("chat")         # same, but returns None if the agent lacks it
mod = load_capability("usage", agent="hermes")   # target a specific agent
```

A **capability** is just a module `adapters/<name>/<capability>.py`. A core
router asks for a capability and forwards to it; it never branches on the agent
name. A missing capability module is normal: the router returns its empty/501
shape. An import error inside an existing capability is an implementation error
and is raised rather than being misreported as unsupported.

Capabilities in use today:

| capability | what it provides | openclaw | claude_code | codex | hermes | antigravity | grokbot | grok_build | opencode |
|---|---|:--:|:--:|:--:|:--:|:--:|:--:|:--:|:--:|
| `adapter` | the `Adapter` class (`run`/`stream`: today's chat path, for agents without a `runtime`) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `runtime` | storm's runtime: plain chat and every storm session (§3.5) | no | ✓ | ✓ | no | ✓ | no | ✓ | ✓ |
| `usage` | `/api/usage` (a module or a `usage/` package) | ✓ | ✓ | ✓ | ✓ | ✓ | no | ✓ | ✓ |
| `models` | `/api/models` via `models.py` (storm runtimes use the catalog: `GET /api/chat/runtimes/{name}/models`) | ✓ | no | no | ✓ | no | no | no | no |
| `models_status` | `/models/status` | ✓ | ✓ | ✓ | ✓ | ✓ | no | no | ✓ |
| `channels_status` | `/channels/status` | ✓ | ✓ | ✓ | ✓ | ✓ | no | no | ✓ |
| `providers_status` | `/providers/status` | ✓ | ✓ | ✓ | ✓ | ✓ | no | no | ✓ |
| `sessions` | session read/convert | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `chat` | `resolve_agent_id` / `handle_prompt` (optional) | ✓ | no | no | ✓ | no | no | no | no |
| `streaming` | SSE shaping | ✓ | no | no | ✓ | no | no | no | no |
| `visualizer_source` | visualizer feed | ✓ | ✓ | ✓ | ✓ | ✓ | no | ✓ | ✓ |
| `routes` | agent-owned `APIRouter` (active-only); a runtime ships none (§3.4) | ✓ | no | no | ✓ | no | no | no | no |
| `agents` | `/api/agents` CRUD | ✓ | ✓ | ✓ | ✓ | ✓ | no | no | ✓ |
| `session_prompts` | one session's user prompts, for the Space detail view | no | ✓ | ✓ | no | no | no | ✓ | ✓ |
| `skill_roots` | where the runtime loads skills (`LABEL`, `roots(project)`), for `GET /api/xo-projects/{id}/skills` and project installs; without it, `<home_dir>/skills` only | no | ✓ | ✓ | no | ✓ | no | ✓ | ✓ |
| `model_servers` | local OpenAI-compatible model servers (`saved`, `detect`, `check`, `try_model`, `save`, `remove`), for `/api/chat/runtimes/{name}/model-servers`; without it, 404 | no | no | no | no | no | no | no | ✓ |

`POST /api/chat/prompt` (`routers/cowork_agent/chat.py`, routed by
`services/cowork_agent/storm/plain.py`) runs an agent that has a `runtime` on
storm: a plain session, `{session_id, turn_id}`, its events on storm's streams
(`GET /api/chat/sessions/{session_id}/stream`). An agent without one keeps
today's path exactly: its `chat` capability's `handle_prompt` when it has one,
else the shared `AgentDispatcher` over its adapter's `stream`, read back
through `GET /api/chat/stream/{stream_id}`. An agent with neither a `runtime`
nor a `chat` of its own is refused up front with `501 unsupported`, feature
`chat`. "Capability absent ⇒ graceful default" is the whole design. A
capability may be a module (`usage.py`) or a package (`usage/__init__.py`);
the loader accepts both (`list_capability_providers`).

### 3.3 The dispatch adapter (`adapter` capability)

`adapters/<name>/adapter.py` exposes `Adapter`, a subclass of
[`BaseAgentAdapter`](services/cowork_agent/adapters/base.py):

- **abstract:** the `adapter_name` property.
- **chat (override to chat through `AgentDispatcher`):** `run(question,
  session_id, **kw)` and `stream(...)`; the defaults refuse, and the class
  method `chats()` says whether an adapter overrides `stream`.
- **concrete (override as needed):** `setup()`, `health()`, `load_commands()`.

`services/cowork_agent/registry/adapter_registry.py` instantiates it via
`get_adapter(name, config)` and **auto-discovers** adapters by scanning for
`adapters/<name>/adapter.py` (`list_adapters()`). There is **no** hand-maintained
registry dict.

### 3.4 Agent-owned routes

Endpoints that exist only for one exception agent (e.g. hermes profile management)
live in `adapters/<name>/routes.py` as a `router: APIRouter`. `_active_agent_routes()`
in `routers/cowork_agent/__init__.py` mounts it **only when that agent is the Space's**.
This is why per-agent route counts differ (see §5).

A runtime ships no `routes.py`: its surfaces are served on every Space by core
routers that load its capability per call, for the Space's agent on the old URL
and for any runtime under `/api/chat/runtimes/{name}/` (e.g. `remote_control.py`
behind `/api/remote-control/*`, `usage.py` behind `/api/usage/*`). Route parity
fails if a runtime ships one.

### 3.5 The runtime contract (storm)

`services/cowork_agent/adapters/contract.py` is the one interface storm's
engine runs a session through on any agent CLI: a `SessionSpec` in, typed
events out, `Host` callbacks back into core. It is stdlib-only pure data
(`tests/test_runtime_contract.py` holds it to that). An agent offers a storm
runtime by adding the `runtime` capability, a package
`adapters/<name>/runtime/` whose `runtime()` returns the `Runtime`; the loader
needs no change.

Runtimes are tested only against fake CLIs, never a real one: `tests/fakes/`
has a scripted engine plus one package of wire-shape builders per protocol
(claude stream-json, codex app-server JSON-RPC, agy stream-json), and
`tests/fakes/host.py` a `Host` whose launcher is the real executor.
`tests/test_runtime_conformance.py` runs every runtime it finds against its
fake. Two tests keep what xo-swarm reads unchanged while this work goes on:
`tests/test_connect_routes.py` (the connect flows' routes under every agent,
hidden aliases included) and `tests/test_frozen_surfaces.py` (`/providers/status`,
`/channels/status`, `xo.json`, claude's `cli_env()` and remote control's env,
plus the rest of the frozen list read through the app by `tests/frozen_probe.py`:
the frozen routes, `/health`, usage and the daily report's payload, provider
keys, secrets, remote control and observation; against
`tests/fixtures/golden/frozen-surfaces.json`, probed in a sealed sandbox).
`tests/test_chat_without_runtime.py` holds today's `/api/chat` for the agents
without a runtime to its golden (H4).

Storm decides what a CLI asks about in `services/cowork_agent/storm/review/`:
a shell parser on `shlex` that refuses what it can't see through (refused
means ask, never allow), tiers computed from the action, never claimed, the
person's rules (parsed words, never text) and XO's default rules, protected
paths (in every checkout of the project: the thread's worktree, the other
threads' and the project folder), and `policy.decide()` in the design's order.
A write XO can't place (a variable, a glob, a sed or awk program that may
write, a patch's own file list) is never covered by a grant or a rule, and
neither is a command with a flag XO doesn't know: it may write a file or
shift which word is which, and GNU tools and git take any unambiguous
prefix of a long option (`--out` for `--output`). Each program XO reads
lists every flag it understands; add to the list, never around it. What runs unasked is an
allowlist: a command reaches a default rule only with flags known to be safe
(`tiers.py`), read the way the program reads them (`options.py`), so an
unknown flag or spelling asks the person instead of slipping through. Every bypass form it must
withstand is a case in `tests/fixtures/storm/policy-corpus.json`; add one
there when you find another.

Each storm surface becomes a `SessionSpec` through a preset
(`services/cowork_agent/storm/presets/`): pure functions over the runtime's
feature list, never its name, with core-owned role prompts in `prompts/`. A
thread runs in `auto` only where the runtime reports `permissions.auto` as
`native` (its CLI's own check decides); elsewhere XO's policy answers.

Agents speak through `xo_comms`, an MCP server xo-space serves itself at
`POST /mcp/space-comms` (`routers/cowork_agent/storm/comms.py`, loopback only,
hidden from OpenAPI). Each session gets a Bearer token minted when its process
attaches, bound to that epoch (only its sha-256 is stored, in `comms_tokens`);
the token decides the role and the role its tools (`storm/comms/tools.py`).
Every call is one store transaction with a `comms.call` event. The
conversation it acts on (chats, messages, threads, hops, chat memory) is
`services/cowork_agent/storm/chats/`. Tests drive it with the fake CLI's `mcp`
step, which calls the endpoint over HTTP as the real CLI does
(`tests/storm_comms_kit.py`).

The person's side is `/api/chat/chats*` and `/api/chat/router*`
(`routers/cowork_agent/storm/{chats,router}.py`): a message on a timeline goes
through the router (the coordinator by default; a decision model when the
Space or the chat chooses one, with its key in `<state>/secrets/router.env`,
`services/decision_models/`: one `Provider` interface, each provider a package
beside it, `levanto/` for Sage and `jev/` for Jev, whose `client.py` alone
names its host; both make the one HTTP call in `transport.py`), a message in
a thread to its agent. When a session's input ends, `storm/chats/lifecycle.py`
runs the reply gate, a thread's card and status hop, and recycles a
coordinator that is due.

**Owner-reply contract.** For `workspace-coordinator`, `project-coordinator`
and `thread` (`GATED_ROLES`), visible output must be a comms call. A
terminal or routing call, a blocking `ask`, or `propose_project` answers
the input. A thread answers the owner with `reply`, `react`,
`no_reply_needed` or `share_files` (`OWNER_ANSWERS`; an `ask` to the
founder too). `report` and `submit_result` do not. If the input ends with
none of those and was not failed or stopped, lifecycle wakes the session
once with reason `reply-gate` (`GATE_TEXT` / `OWED_TEXT` / `ACK_TEXT`).
Ignore that wake and the turn is `turn.unanswered`. Plain chat has no
gate.

Saved permission settings on a chat or thread (`intelligence.permissions`)
are `auto` (the CLI's own classifier; XO policy does not run) or `skip`
(the CLI's skip/bypass mode; XO policy does not run). `NULL` is Auto for a
chat and the project's setting for a thread. Presets map those names
through `SETTING_TO_MODE` (`auto` → `auto`, `skip` → `bypass`). Schema 13
migrated the old `auto_xo` setting to `auto` and `auto_reviewed` specs to
`auto`. Coordinators always run in `deny_unasked`; they do not take the
saved Auto/Skip setting.

**Effort catalog.** An effort is the CLI's own id (`EFFORT_ID_PATTERN`,
max 32 chars), not a fixed enum. `storm/engine/catalog.py` holds each
runtime's models and efforts (`Catalog.of` / `efforts` /
`unknown_efforts`). `GET /api/chat/runtimes/{name}/models` returns them.
Presets pick a default (`thread`/`job`: `high`; coordinators: `low`;
workspace coordinator: `medium`) then `intended_effort`: the pin, else
the preset if the model lists it, else the model's default. A model with
`takes_effort=False` gets none.

A forward of the owner's own workspace-chat message into a project opens a
**workspace request** (`storm/chats/requests.py`, store v11): its id is the
forward hop. Threads that serve it, and that coordinator's direct answer or
failure, move it (`open`, `answered`, `done`, `stopped`, `failed`,
`cancelled`) and tell the workspace coordinator. A relay between projects
(`ask_id`) is not a request. Once it leaves `open`, a follow-up from the
workspace is a new forward, so a new request. There is no dedicated HTTP
router: comms and lifecycle own it (`read_state` is a comms tool).

Grok Build and OpenCode speak ACP (`services/cowork_agent/acp/`):
`AcpRuntime` always opens with XO's tool guard (`ToolGuard`); a CLI that
does not run the hook is refused (`spec_refused`). Grok Build adds its own
question request (`_x.ai/ask_user_question`) and mid-turn steer
(`_x.ai/interject`). Plan windows stay in the grok app (`grok usage`); XO
has per-turn token counts only. OpenCode (`opencode acp`, min 2.5.0) puts
XO's plugin and a unix-socket gate (`OpencodeGate`) in front of tool
calls, and can use local OpenAI-compatible model servers (`model_servers`).
Antigravity keeps its own ACP inside `adapters/antigravity/runtime/`.

Which runtime a thread uses is the Space's runtime policy, overridable per
chat (`GET`/`PUT /api/chat/runtime-policy` and
`/api/chat/chats/{chat}/runtime-policy`). `POST
/api/chat/chats/{chat}/threads/{ts}/continue` hands a thread's work to
another runtime (`agent?`, `model?`, `effort?`, `reason?`).

---

## 4. Adding a new agent: "drop two folders"

No core file changes. To add agent `foo`:

1. **`config/agents/foo/manifest.json`**: `name`, `binary`, `home_dir`,
   `env_file`, `config_file`, `agents_dir`, `api` block, `commands` templates,
   `providers`/`channels` recipes. (Copy an existing manifest and adjust.)
   A CLI that keeps its files beside the person's (XDG folders such as
   `~/.config/<cli>`) lists them in `own_dirs`; otherwise the top folder of
   `home_dir` is protected as the CLI's own.
2. **`config/agents/foo/capabilities.json`**: the Models/Data/Channels/Secrets
   UI flags that drive `xo.json`.
3. **`services/cowork_agent/adapters/foo/adapter.py`**: `class FooAdapter(BaseAgentAdapter)`
   implementing `run`/`stream`/`adapter_name`, then `Adapter = FooAdapter`.
4. Add only the capabilities you need (`usage.py` or a `usage/` package,
   `models.py`, `sessions.py`, `routes.py`, …). Skip the rest: their
   endpoints degrade to empty/501.
5. To chat on storm, add `adapters/foo/runtime/` whose `__init__.py` exposes
   `runtime()` returning a `Runtime` (`adapters/contract.py`). A runtime ships
   no `routes.py` (§3.4). Copy an existing `runtime/` (Claude Code's stream-json,
   Codex's app-server, or Grok Build / OpenCode's ACP) rather than inventing a protocol.
6. (Optional) `lifecycle/` (install / sign-in / update), `settings.sh` /
   `agent.sh` / `troubleshoot.py`. A `lifecycle/` whose manifest has no
   `install` command fails a guard.

Run with `AGENT_NAME=foo python server.py` and validate (§5), then confirm you
didn't leak the agent name into core (the modularity invariant, §6).

---

## 5. Running & validating

The project venv is `venv/bin/python` (it has fastapi/uvicorn; the system
`python3` does not).

```bash
# Run
./cowork-api.sh dev                                # native venv + reload
PORT=5010 ./cowork-api.sh dev                      # choose another native port
AGENT_NAME=hermes venv/bin/python server.py        # boot a specific backend
```

The full local setup and configuration guide is in
[`INSTALLATION.md`](INSTALLATION.md). How the same tree serves both cloud and
local deployments (the environment contract that selects behavior) is §9.

**Validation playbook, run before every commit:**

```bash
# 1. Import gate + route parity under every agent, in one command. Asserts the
#    invariant (core + own routes.py, nothing leaked) rather than a count;
#    per-agent totals differ by design and drift with every route added.
venv/bin/python scripts/check_route_parity.py     # --list to dump the sets

# 2. Modularity invariant (§6): no agent name in core code, checked by the
#    committed AST guard.
venv/bin/python -m pytest -q tests/test_modularity.py

# 3. Smoke where data exists: list_models() per agent; /api/usage,
#    /models/status, /channels/status, /providers/status, /api/sessions non-5xx
#    (501 only where a capability is intentionally absent).
```

Per-agent route counts differ by design (the route de-leak): non-hermes agents
don't carry the `/api/channels/hermes/*` and `/api/config/hermes*` routes.

---

## 6. The modularity invariant

**No core file may name a specific agent (`openclaw`/`hermes`/`claude_code`) in
code.** Core is everything except the two agent-owned trees:
`services/cowork_agent/adapters/<name>/` and `config/agents/<name>/`. Agent
names may appear in those trees only; everywhere
else, resolve by `AGENT_NAME` through the capability loader.

The rule is checked by `tests/test_modularity.py`, run before every commit
(§5). A small documented allowlist covers two frozen exceptions, the guard's
`ALLOWED`, kept identical to this list:

- the `claude_code` safe-boot default in `agent_registry.py`,
- the `/providers/status` OAuth keys (`claude_code`/`codex`) in `providers_status_lib.py`.

The guard reads every core Python file's syntax tree, so docstrings and
comments, which are prose, never count. It discovers the agents (each
`config/agents/<name>/` and `adapters/<name>/` package) and their CLI names
(each manifest's `binary`, such as `claude` and `agy`), and fails on any of
them as a whole word in a string, an identifier, an attribute, a definition,
an argument or an import. Core means every file git tracks or would track,
except the two agent-owned trees and `tests/` (tests drive each adapter
against its own fake by design); `scripts/` and `plugins/` are core. The
namings that predate the guard (mostly each agent's connect and setup flow,
whose URLs are frozen) are listed in its `PREDATING` with how many times; a
count may only fall, and no other file may name an agent. A new naming fails
the test with its file and line: reach the agent through the capability loader
or the runtime contract's features instead.

---

## 7. Conventions

### Placement: cowork_agent/ is for the agent, services/ is for the Space

Only code that is specific to running an agent belongs under
`services/cowork_agent/`: the adapters and their loader, the engine and
registry, session and chat plumbing, skill installation, the watcher that
tails an agent's native store. Anything a person uses as much as the agent
does is a property of the Space and lives as a top-level package under
`services/`: the Inbox (`services/inbox/`), connections polling
(`services/connections/`), the swarm client (`services/swarm_api/`), and a
project's files as the person sees and edits them (`services/project_files/`:
the path rules, reading with a version, the guarded save, the edit log and
undo, what a worktree changed; storm only reads its edit log, to tell agents
what the person changed, and never writes a file for the person). A view
that exists only for one frontend, the xo-coworker UI, is not core either:
it goes in `services/coworker/`, with its routes under `/api/coworker/`
(`routers/cowork_agent/coworker/`), and reuses the core's primitives (path
safety and the `.xo` rules, the repository lookup, `git_safe`) without
copying them, so the core stays what Space needs to run. (The GitHub page's
routes, `coworker/github.py`, are the one exception to the URL: they keep
`/api/xo-projects/{id}/github/…` beside the core's issue list, which the page
already read there.) `GET /api/xo-projects/{id}/github/pulls` lists pull
requests; one pull's `conflicts` come from `git merge-tree` on the project's
clone. Settings Updates (coworker only, not Space UI) is
`/api/coworker/updates/`: `GET status`, `POST apply` (localhost, 202
`{run_id}`), `GET runs/latest`. Apply rebuilds `/opt` from the chosen
branches of both repositories; a space restart puts the image's shipped
version back, so there is no rollback. The
test is the consumer, not the dependency: connections polling talks to
Composio, which the agent also uses, but a person configures and reads it
from the Connectors and Inbox tabs, so it is Space code. By the same test
the connectors themselves (`services/cowork_agent/connectors/`, Composio
included) serve people as much as agents and are candidates for the same
move; they stay where they are until someone takes that on, because moving
them touches upstream-owned routes and tests. New code should not add to
the backlog: put it at the top level unless it exists only to run an agent.
Routes are unaffected by this rule; the `/api/*` surface stays under
`routers/cowork_agent/`.

What the Space packages share lives at the top level too, as small
Space-level modules rather than inside either package: `services/storage/`
(the locked, atomic file primitives and the state root, moved out of the
agent tree; the old `services.cowork_agent.visualizer.{flock,atomic_write,reader}`
and `services.cowork_agent.local_state` import paths still resolve to the
same module objects, so a patch through either path is shared),
`services/timestamps.py` (`parse_ts`, `now_iso`, `iso`), `services/errors.py`
(`ServiceError`, the base every typed service failure subclasses) and
`services/periodic.py` (`run_forever`, the loop under both background
pollers) and `services/git_safe.py` (every XO git command: hooks, fsmonitor
and transports off; the old `services.cowork_agent.storm.worktrees.git` path
still resolves to it). The HTTP side has one shared piece as well,
`routers/cowork_agent/bff/errors.py` (`http_error`, `ForbidExtra`). Between
the two packages the dependency points one way: `services/inbox` imports
`services/connections` (its feeder reads the events, and `inbox.service`
registers a new-events listener with `connections.service` so a poll that
collected something ingests at once); `services/connections` never imports
the inbox.

### The canonical `.xo/`: one definition, every project

Every xo-project carries the same `.xo/`, defined once in
`services/xo_structure.py` (`CANONICAL_FILES`): `project.json`, `todos.json`,
`workitems.json` and `peers.json`. `.xo/` is committed with the project and
travels through git as well as backups; nothing ignores it, because git treats
an ignored file as disposable and a merge would overwrite it silently. The one
exception is `.xo/worktrees/` (`WORKTREES_DIRNAME`): storm's thread checkouts,
kept out of git by an XO-owned `.xo/.gitignore` (`XO_GITIGNORE`) and skipped by
backups, the doctor and `ensure_xo_structure`. The three
store documents start empty, exactly as their owning store first writes them
(built from the store's own `$schema`/`schema` constants), and identity comes
from the identity sink. `ensure_xo_structure(project_id)` is additive only: it
creates what is missing, never rewrites an existing file (an unparseable one
included), touches nothing outside `.xo/`, and never raises. It runs on every
way a project comes to exist: `project_layout.scaffold_project`,
`services/project_management.clone_project`, project sharing's auto-clone, and
the watcher tick, which covers a folder cloned by hand into the projects root
(`ensure_xo_structure_if_changed` costs one `lstat` per project while `.xo/` is
unchanged). A `.xo/` holding `space.json` or `projects.json` belongs to a
former projects root and is left alone. The project template therefore ships
no `.xo/` files. The golden sample is `tests/fixtures/xo-project/`, and
`tests/test_xo_structure.py` holds the module, the sample, the schemas and all
four creation paths to one another: changing the structure means changing the
module and the sample together.

### The state root: one folder per subject

What XO Space keeps on one machine, outside every project, lives in the state
root (`~/.quirq/`, or `QUIRQ_STATE_ROOT`) in one folder per subject:
`projects/` (per-project history keyed by pid, the Space timeline, and where the
watcher stopped reading), `inbox/`, `agents/` (Space-wide agent files),
`skills/` (`sources.json` and GitHub `previews/`, never the skills themselves),
`connections/`, `scheduler/`, `sharing/`,
`usage/` (`telemetry.db` plus how far usage has been reported to XO),
`settings/`, `secrets/`, `engine/` (storm's store, `xo.db`), `upkeep/`,
`run/` (the engine lock
and live sessions' folders), plus `cache/` and `logs/` (safe to delete) and
`.locks/` (internal). `services/storage/layout.py` names each folder once.
`services/storage/migrations.py` is how files get there from where earlier
releases kept them: its `MOVES` list holds one block per layout change, and
`migrate_layout()` runs first in the server lifespan, moves a file only when its
new home is empty, and never raises: when both exist, the new copy wins and
the old one stays with a warning. Old copies of history (the command log) are
not moved onto the live file but each into its own archive name, which is
always free, so that case cannot arise for them. A new store puts its files under the Space UI section and page that shows them
(`<section>/<page>/`, e.g. `inbox/activity/`; a new data source copies
`connections/<toolkit>/`: `config.json`, `state.json`, `events.jsonl`) and, if
files move, adds a block of `Move`s.
Storm's store (`engine/xo.db`) changes shape only through
`services/cowork_agent/storm/store/migrations.py`: a schema change bumps
`SCHEMA_VERSION` (this build is 13: v6 task reports, v7 thread delete, v8
worktree detail, v9 event indexes, v10 saved permissions, v11 workspace
requests, v12 effort as a CLI id, v13 permissions `auto`/`skip` only;
`auto_xo` became `auto`, `auto_reviewed` specs became `auto`), adds its SQL as
the next entry of `STEPS` (it adds tables,
indexes, triggers and columns, a column going last in its table in
`schema.sql` too, and may drop a column; a CHECK change rebuilds that one
table, as v5 did for `intents` and v12/v13 did for `intelligence`), and copies
the new schema into the sample `xo.db.sql`. An older store is
rehearsed in memory first, then migrated in one transaction; one that doesn't
fit is refused untouched. `tests/fixtures/storm_store_v1.sql` stands for the
stores already on disks and is never edited.
The sample is `tests/fixtures/quirq-state/`; `tests/test_quirq_state_layout.py`
fails until the code and the sample agree. Records inside follow four rules:
project data carries `pid`, times are ISO-8601 UTC ending in `Z`, event lines
start with `ts` and `type`, and data files carry a `schema` number.
Uninstall removes the state root but keeps `secrets/`, so credentials
(`secrets.env`, `token.json`) survive a reinstall; the Composio stores stay in
`~/.config/composio/`.

### One executor for external commands

Every subprocess xo-space starts goes through the `utils/commands/` package
(`__init__.py` is the executor; `scheduler.py`, beside it, runs registered
commands manually or on a fixed interval; see [Setup process controls and commands](#setup-process-controls-and-commands)):

`run(argv, ...)` / `run_sync(argv, ...)` for Python callers with a literal
argv (a cancelled `run` kills the child's whole process group before the
cancellation travels on), `spawn_stream(argv, cwd=, env=, label=)` for a
long-lived process that streams lines (an agent CLI in a session: stdin
writes, stdout lines up to 64 MiB, stderr always drained, `terminate(grace)`
for the whole group, listed by `live_processes()` until it exits; boot
recovery stops a lost one, and whatever is left in its session, with
`reap_orphan(pid, start_ticks)` for rows from this `boot_time()`), and `CommandSpec.from_json({...})` + `run_spec(spec)` for anything
described as data (the skill catalog, manifests, future automation). The
spec is `{"argv": [...], "cwd", "env", "timeout"}`; a `command` string is
accepted for hand-written config but is split by `split_command()` with
POSIX quoting, never handed to a shell, and refused outright when it holds
`&&`, `|`, `;`, a redirection or `$()`. The skill catalog is the one
data-driven consumer today: `_normalize` builds a `CommandSpec` per step, so
cwd and timeout are validated once, by the spec, and `install` runs each
step with `run_spec`. Untrusted values (a repo name, a branch, a path from a
request) go into **one** argv slot via `safe_arg()`, which rejects anything
starting with `-` so it cannot become a flag (argument injection, the
quieter cousin of command injection, CWE-78).

`tests/test_command_executor.py` enforces this: no shell form may appear
anywhere (`shell=True`, `create_subprocess_shell`, `os.system`/`popen`, the
`os.exec*`/`os.spawn*`/`posix_spawn` family, `pty.spawn`), and both a direct
`subprocess` / `create_subprocess_exec` call and an `import subprocess` are
allowed only in the runner and in its `MIGRATION_BACKLOG` list, which may
only shrink. Converting a file means removing it from that list.

The one interactive exception is `spawn_pty(argv, cwd=, env=, ...)`, also in
the runner: it starts a program on a pseudo-terminal for a person to drive
(the terminals of section 12). Its child gets a controlling terminal through a
one-line `os.login_tty` shim (`preexec_fn` fails under uvloop, which uvicorn
runs, and is unsafe with threads), its output is read on the event loop under
a byte budget, and only the argv is logged, never what is typed or printed.


### Setup process controls and commands

`GET /space/server/status` reports `restart_mode` and an `instance_id` that
changes on each process start. Setup's **Restart server**, **Apply & restart**
and post-update button all call the localhost-only `POST /space/server/restart`.
The old `/api/runtime-config/restart` URL remains a localhost-only alias.

| Mode | Detection | Restart behavior |
|---|---|---|
| `managed` | `QUIRQ_MANAGED_CONTAINER` is true | Deferred SIGTERM; the supervisor brings the process back. |
| `native` | `cowork-api.sh` is executable and `/tmp/xo-space.pid` identifies this server or its wrapper | A detached `cowork-api.sh restart-owned` validates the managed/server PIDs under the runner lock and stops only that installation before starting its replacement. |
| `foreground` | No matching native pid or managed supervisor; includes reload mode | HTTP 409, disabled UI control with “Ctrl-C and re-run”. |

The footer and Setup share a status probe; Setup reloads only after a new
instance responds, including in containers where the PID can stay the same.

Setup's Jobs card (Repeating and One time jobs) uses `/api/schedules` and the
existing `CommandSpec` executor. A job repeats when `every_seconds` is set. With
`every_seconds` omitted or null it does not repeat: with `first_run_at` it is
one-time (the tick runs it once at that instant, a past one at once, then clears
`next_run`; the job and its history stay, and saving it with the same time does
not run it again), and without `first_run_at` the tick never launches it (Run
now only). The UI's plain-language schedules ("every day at 02:00", "starting
1 Oct") live only in `space_ui/js/core/jobs.js`, which translates them to
`every_seconds` plus a `first_run_at` anchor; the API has no notion of presets. `description` is optional. An interval change resets the
schedule grid; switching to manual clears `next_run` and keeps the history.
All create/update/delete/run routes are localhost-only; browser requests must also come from the same loopback origin. Local CLI clients may omit Origin. Manual execution keeps
single-flight and `XO_SCHEDULER_MAX_CONCURRENT` (409 when busy). GETs and run_now
harvest completed runs without launching jobs, so manual results stay visible
with the watcher disabled. A timeout is required for every saved command.

Files live under `<quirq state>/scheduler/`: `jobs.json` definitions, `state.json`
execution state, append-only `runs/<id>.jsonl` history (one line per run, starting with `ts` and
`type`) and `<quirq state>/logs/scheduler/<id>.log` full
output. Deleting a definition keeps its history and logs. The UI shows the latest
20 records, each with status, return code, duration and up to 2000 output characters.
These saved jobs and results are user data; deleting the state root loses them.

A job of `kind: "agent"` (storm's jobs, `services/cowork_agent/storm/jobs/`) runs no
command: each fire opens a thread in the project chat it names (`chat`), with its
`prompt` marked as the owner's (whoever made the job through the route) and optionally its own `agent`, `model` and `effort`.
Storm registers the scheduler's agent runner at its boot (`set_agent_runner`); until
then a due agent job waits and Run now answers 503. A fire's time is kept in
`state.json` before it is handed over and storm opens one thread per (job, fire time),
so a duplicate tick, a manual run in the same second or a restart never opens two.
Agent runs are single-flight but don't count against `XO_SCHEDULER_MAX_CONCURRENT`;
their run records carry `chat_id` and `thread_ts` instead of output. The person
creates one with `POST /api/schedules` (checked by storm, no review item); an agent
only asks, through the `create_job` comms tool, and the job exists once the person
allows the review item (`approved_by: {review_id}`). Setup's Jobs card lists command
jobs only.


- **Thin routers, logic in services.** Endpoints live in `routers/` via
  `APIRouter`; business logic lives in `services/`. `server.py` is the only file
  that wires the routers.
- **Backward compatibility is sacred.** Don't change any endpoint path, request
  schema, or response shape without an explicit ask. Behavior-preserving moves
  over rewrites.
- **The project folder is sacred.** Never write chat content, credentials, or
  anything that wouldn't survive a `git push` into `<projects root>/<id>/`. Chat
  content stays in each runtime's own home (`~/.claude/`, `~/.openclaw/`, …).
- **Async** for all network/subprocess work. **Never log** tokens or secrets.
- One concern per commit; validate (§5) before each.

OpenClaw's `config/agents/openclaw/agent.sh stop` waits up to 90 s (default 90 s,
then SIGKILL) so a busy gateway can close plugins; `restart` always uses 10 s to
fit `/gateway/restart`'s 30 s timeout. New installs pin the CLI at 2026.12.2
(`OPENCLAW_VERSION` overrides) and write `openclaw.json` through
`openclaw config set --batch-json`, which refuses retired keys. Start and
restart refuse an invalid config; a gateway that exits 78 is not retried.

---

## 8. Recent cleanup (2026-06-08)

The agent-modular refactor was finished and tidied:

- **`config/models/` reorg**: model clients moved into per-model folders:
  `claude_code/client.py` and `codex/client.py` (was flat
  `claude_code_client.py` / `codex_code_client.py`).
- **De-branched shared code**: `skill_installer.py` now resolves install
  targets from each manifest's `home_dir` (was hardcoded `~/.claude`/`~/.openclaw`);
  the `connect/claude-code` and `connect/codex` auth routers write the token to the
  active agent's `env_file` (was hardcoded `~/.openclaw/.env`). Codex's
  openclaw-gateway config writes are intentionally left (old but needed; schema
  is openclaw-specific) and allowlisted.
- **Dead code removed**: the unused `seed_openclaw_status` alias.
- **Modularity invariant documented**: §6 codifies "no agent name in core
  code"; a local AST guard (kept out of the repo) can check it.

Full record: `docs/refactor/STATUS.md` and `HANDOFF.md` (local).

---

## 9. Cloud vs local: the runtime contract

The same tree runs in two deployment shapes: **cloud** (the workspaces launched
on the platform) and **local** (a developer's `curl | install`). There is **no
`mode` flag**. The difference is a small set of `QUIRQ_*` environment variables,
each read at the one seam where a behavior must differ, all defaulting to
**cloud-safe** values. Cloud is therefore "set almost nothing"; local opts in.

Who sets them:

- **Cloud**: built and launched entirely by the external `xo-coder-templates`
  repo. The image bakes this repo + its venv + the agent CLI; the coder
  `startup_script` writes `.env` with `AGENT_NAME`, `XO_API_KEY`,
  `CHAT_API_BASE_URL` and leaves the `QUIRQ_*` vars at their defaults. Launch is
  `venv/bin/python server.py`. There is **no cloud packaging inside this repo**.
- **Local**: a native run on the developer's own machine (not a container).
  `install.sh` starts the server directly and writes the resolved profile to
  `~/.quirq/settings/runtime.env`. It exports `STAGE=local`, `QUIRQ_SKIP_BOOT_INSTALL=1`
  (only `requirements.txt` in `venv/`; the boot hooks must not apt-install,
  nvm-fetch Node, or `npm -g` anything on a real machine), and the `QUIRQ_*` /
  path variables below.

> **Invariant: keep mode out of business logic.** No core file asks "am I local
> or cloud?"; each seam reads its own specific variable, and the unset/default
> path is the cloud path. When adding a feature that must differ between
> deployments, **add a new `QUIRQ_*` gate with a cloud-safe default and read it
> at the seam**; never scatter `if local:` branches through handlers. This is
> the same spirit as the modularity invariant (§6): resolve by config at one
> point, don't entangle the core. (A single `XO_MODE` umbrella flag was
> considered and deliberately deferred: it would either collapse these
> independent knobs into two rigid presets or invite exactly the scattered
> mode-checks this invariant forbids. If one entry point ever becomes necessary,
> add it as a thin layer that only supplies *defaults* for the variables below,
> each still individually overridable, and never read it inside a seam.)

The gates (authoritative values live in `install.sh` for local and the coder
`startup_script` in `xo-coder-templates` for cloud; this is the map):

| Variable | Controls | Cloud (default) | Local (native) | Read at |
| --- | --- | --- | --- | --- |
| `AGENT_NAME` | active backend adapter, **orthogonal** to packaging | set per template (e.g. `codex`) | set by install (default `claude_code`) | `registry/` |
| `AGENT_NAMES` | a JSON list of runtimes that boot installs and sets up besides `AGENT_NAME`'s; never decides which agent answers | set by the XO Cowork template (e.g. `["codex","claude_code"]`); unset elsewhere | unset | `registry/` (`listed_agents`) |
| `XO_PROJECTS_ROOT` | workspace whose sub-folders are projects | set by the template | installer: the launch directory. Unset in Python (`project_layout.xo_projects_root`) falls back to `~` and creates it on read | `project_layout.py` |
| `STAGE` | marks a local run; drives the port fallback | unset / non-local → pass-through | `local` | `utils/local_port.py` |
| `QUIRQ_STATE_ROOT` | persistent local-install state dir | unset → `~/.quirq` | `<launch-dir>/.quirq` | `services/storage/paths.py` |
| `COMPOSIO_STORE_DIR` | Composio local store dir (sessions + action prefs) | unset → `~/.config/composio` | unset → `~/.config/composio` | `connectors/composio/paths.py` |
| `QUIRQ_RUNTIME_FILE` / `QUIRQ_SECRETS_FILE` | extra env / secrets files loaded at boot | unset (secrets injected via env) | `<state>/settings/runtime.env`, `<state>/secrets/secrets.env` | `server.py` (dotenv load) |
| `PORT` + `resolve_server_port` | bind port | binds the given port as-is | explicit `PORT`; when it is the `5002` default and busy, shifts `5002→5003` | `utils/local_port.py`, `server.py` |
| `QUIRQ_SKIP_BOOT_INSTALL` | skip boot-time dep/skill install | default (image pre-bakes deps) | `1` | `server.py` (`_boot_installs_disabled`) |
| `QUIRQ_WATCHER_SOURCE_MODE` | visualizer telemetry ingest source | default `active` | `all` | `services/cowork_agent/visualizer/watcher.py` |
| `XO_SPACE_ID` | this workspace's id at the swarm; the commit relay parks without it. Also the Composio `user_id` (unset → `xo-space-default`) | set by the template (pending) | unset unless the user sets it | `services/cowork_agent/project_sharing/config.py`, `services/cowork_agent/connectors/composio/byo_key.py` |
| `PROJECT_SHARING_ENABLED` / `PROJECT_SHARING_POLL_INTERVAL_SECONDS` | commit relay brake / cadence (flat, default 60s) | defaults | defaults | `services/cowork_agent/project_sharing/config.py` |
| `QUIRQ_PUBLIC_URL` | externally reachable base URL | unset | `http://localhost:${PORT}` | `runtime_config.py` |
| `QUIRQ_TERMINAL_ENABLED` | browser terminals (section 12); on unless `0`/`false`/`off`/`no` | default (on) | default (on) | `services/terminal/config.py` |
| `QUIRQ_TERMINAL_MAX_SESSIONS` / `QUIRQ_TERMINAL_DETACHED_TTL_SECONDS` | running-terminal limit (8) / close a terminal nobody watched for this long (86400; 0 = never) | defaults | defaults | `services/terminal/config.py` |
| `QUIRQ_TERMINAL_SHELL` / `QUIRQ_TERMINAL_ENV_DENY` | the program a terminal runs (else `$SHELL -l`) / extra variable names kept out of its environment | unset | unset | `services/terminal/` |

Because both shapes register the **same** routes (verified: the local route set
minus the cloud route set is empty), cloud vs local never changes *which
endpoints exist*, only the runtime behaviors above. That is what makes one tree,
one branch, serve both.

---

## 10. Connectors: Composio

Composio gives the active agent tools in the user's own SaaS accounts (Gmail,
Google Workspace, Notion, Figma, Slack, Telegram) via [Composio](https://composio.dev).
OAuth toolkits and key-based ones (Telegram takes a bot token) share one connect flow.
It is laid out like every other connector: logic under
`services/cowork_agent/connectors/`, HTTP surface under `routers/cowork_agent/connectors/`:

| module | what it serves |
|---|---|
| `routers/cowork_agent/connectors/composio.py` | `/api/connectors/composio/...`: backend/api-key, toolkits, connect/disconnect, accounts, tools, prefs, the OAuth callback |
| `routers/cowork_agent/connectors/composio_mcp_proxy.py` | `/mcp/composio-proxy/...`: the loopback reverse proxy agents reach Composio through |
| `services/cowork_agent/connectors/composio/` | `service.py`, `byo_key.py`, `client.py`, `identity.py`, `mcp.py`, `action_prefs.py`, `categories.py`, `paths.py` |

### 10.1 Bring your own key

**Composio runs only when the user supplies their own Composio API key.** There is no
swarm fallback and no XO sign-in. The key comes from `COMPOSIO_BYO_API_KEY` or, failing
that, an owner-only file (`~/.config/composio/api_key.json`, 0600; `COMPOSIO_STORE_DIR`
relocates it). The env var wins over the file. `byo_key.py` owns this: `api_key()`,
`source()`, `configured()`, `require()` (raises `ComposioKeyRequired`), `save()`/`clear()`,
and the auth-config cache. The key is never sent to XO and never returned in any response.

**Identity is local.** The Composio `user_id` is `XO_SPACE_ID`, or the fixed default
`xo-space-default` when that is unset (`byo_key.user_id()`, no network, never raises). Two
installs sharing that id and the same key see the same connections; which toolkits a
workspace may use is still decided per workspace (see 10.2). The connector routes are
gated by `routers/browser_guard.origin_allowed` (a cross-site browser request is refused);
they carry no session bearer.

**The SDK client.** `client.py` talks to Composio directly with the user's key, exposing
the same call shapes `service.py` uses (`connect`, `connection_status`, `list_connections`,
`set_alias`, `disconnect`, `list_tools`, `create_session`, `update_session`,
`delete_session`). It is memoised on the key value and imports the `composio` package
lazily, so a missing install only affects the Composio routes. Every call first runs
`byo_key.require()`, so with no key configured the routes answer `409 composio_key_required`
and `/toolkits` reports `key_configured: false` with each toolkit `NEEDS_KEY`.

**Auth configs are handled for the user** (`client.auth_config_for`): on first connect of a
toolkit it lists the project's auth configs and reuses an enabled one, otherwise it creates
a Composio-managed OAuth config (or an API_KEY config for Telegram). The id is cached
against the key's fingerprint, so a key change rebuilds it. `COMPOSIO_CALLBACK_URL` stays
required (this deployment's public callback, registered on the Composio auth configs).

**Saving or clearing a key** (`PUT`/`DELETE /api/connectors/composio/api-key`, refused with
409 when the key comes from the environment) re-stamps `sessions.json`: its `backend`
fingerprint changes, so the stored tool-router session is dropped (a session minted under
one key is invalid under another) while the local proxy tokens are kept, so agents' MCP
configs keep working without a restart. Pins in `space_scope.json` that pointed at the old
project are pruned on the next session build; the user reconnects each app.

### 10.2 Workspace isolation lives in the session

Connections are account-wide. What keeps one workspace out of another's connectors is
the **Composio tool-router session**, built per workspace in `service._session_config`
from `connectors/composio/space_scope.py`:

```
composio.create(
    user_id            = byo_key.user_id(),           # shared by installs with the same id
    toolkits           = {"enable": [...]},           # this workspace's allowlist
    connected_accounts = {"gmail": ["ca_..."]},       # this workspace's pins
    tools              = {"gmail": {"disable": [...]}},   # action_prefs.json
    mcp                = True,
)
```

Three properties of Composio's API make this a real boundary rather than a convention:

- the `toolkits` allowlist is checked **before** Composio looks up a connection;
- `connected_accounts` is an **exact override with no fallback**: "adding another
  account later does not change an explicit pin";
- the MCP endpoint and `session.tools()` are backed by the same session, so a pinned
  session pins the agent too.

**Fail closed: a toolkit with no entry is off.** Without a pin, Composio resolves the
*most recently connected* active account at execution time, so a connect performed in a
sibling workspace would silently repoint this one. The single concession to ergonomics is
that the workspace which ran the OAuth flow enables and pins the result immediately
(`space_scope.adopt_connection`, called from the status poll; the callback itself
carries no account id). Every other workspace starts empty and opts in.

A workspace with nothing enabled gets **no session at all** (`NoToolkitsEnabled` → 409).
Composio's behaviour for an empty allowlist is unspecified and "everything" would be the
catastrophic reading of it, so the session is never created in that state.

**Stale pins are pruned before every create and update**
(`service.prune_scope_to_live_accounts`). Composio requires a pinned account to exist and
be enabled, and one stale id fails the *whole* session, not just its toolkit. A connection
deleted from another workspace cannot reach into this pod's store, so this is what makes
that deletion self-heal here.

That distinction is also why disconnecting is two operations: **Turn off here** edits this
workspace's scope and nothing else, while **Delete connection** calls
`connected_accounts.delete` and removes it from every workspace of the account.

### 10.3 The MCP proxy

Agents reach Composio through `/mcp/composio-proxy/u/<token>`, a loopback reverse
proxy (`connectors/composio_mcp_proxy.py`), never directly. That is deliberate: the proxy injects the
Composio credential server-side, so **no API key is ever written into an agent's
config file**. `_forwarded_headers` strips the client's `authorization` on the way
out. `service.install_gateways()` installs that URL into every agent whose manifest
declares an enabled `mcp` block, and nothing else does: there is no manual endpoint
and no button. `service.gateway_reconcile_loop()`, the lifespan task, runs one sweep at
boot, retries with backoff (5 s → 300 s) after a sweep that failed unexpectedly,
stops after one console line when the sweep is skipped (no agent declares an `mcp`
block, or no Composio API key is configured), and otherwise sweeps
every `COMPOSIO_MCP_RECONCILE_INTERVAL` seconds (default 600; `0` = no periodic pass).
Saving a key (`PUT .../api-key`) runs a sweep at once, so a key added after boot
needs no restart.
`GET /api/connectors/composio/toolkits` also kicks a rate-limited background sweep, so
opening the Connectors tab is what pressing "Reinstall MCP gateway" used to be.

Sweeps are single-flight (one asyncio lock) and idempotent: `mcp.apply` reports
`changed: False` for a file that is already current, so an idle tick never writes, and
the blocking half (reading or minting the token, then the file writes) runs in a worker
thread. The periodic pass is what repairs the cases the button existed for: a config file
that appeared after boot, an agent that rewrote its config and dropped the entry, and a
pod whose token store was lost (the sweep mints a fresh token and rewrites every config).
The `/mcp/cowork-proxy/...` aliases are the pre-rename paths; unscoped routes exist only
to 401 a stale config with a useful message.

**The install is declarative.** Each agent describes its own gateway shape as an
`"mcp"` block in `config/agents/<name>/manifest.json`, and `composio/mcp.py` is the
single writer that reads it; there is no per-agent Python, and adding an agent is
adding a block. The manifest loader ignores keys it does not know and keeps the whole
document on `AgentManifest.raw`, the same seam the `providers` and `channels` recipes
use, so this needed no registry change. Today's four:

| agent | file | format | key path | entry |
|---|---|---|---|---|
| claude_code | `~/.claude.json` | JSON | `mcpServers.composio` | `{"type":"http","url":…}` |
| codex | `$CODEX_HOME/config.toml` | TOML | `mcp_servers.composio` | `{url:…, enabled:true}` |
| hermes | `~/.hermes/config.yaml` | YAML | `mcp_servers.composio` | `{url:…, transport:"streamable-http", enabled:true}` |
| openclaw | `~/.openclaw/openclaw.json` | JSON | `mcp.servers.composio` | same as hermes |

A block sets the target file three ways, in precedence order: an explicit `path`,
`home_env` + `path_in_home` (env override, else the manifest's `home_dir`; this is
how codex follows `$CODEX_HOME`), or the manifest's own `config_file`, which is
already the right file for three of the four. `entry` is written verbatim with
`{proxy_url}` substituted; `legacy_names` are purged on every write so a rename can't
leave two keys pointing at the same proxy and list every tool twice.

The TOML path splices text instead of round-tripping the document (the stdlib has no
TOML writer, and that config is hand-written with comments), so it re-parses its own
output and aborts if anything outside the managed table moved. Across every format,
two rules hold: a config that failed to parse is never rewritten, and an existing
file's permissions are preserved. An agent without a block is not a bug: antigravity, grok_build and opencode
have none and are simply skipped. A block can also say `"enabled": false` to opt an agent
out of the automatic install without deleting the recipe (the sweep would otherwise
re-add an entry removed by hand); nothing already written is removed.

> An agent's MCP config is **machine-global**: one file in the server's own `$HOME`.
> That is not a multi-tenancy problem: one pod serves one person, and the config points
> at that pod's only principal. It does mean per-user isolation on a shared host would
> require one process per user, which is exactly how xo-space is deployed.

### 10.4 Operator setup

The operator supplies two things; nothing else is created by hand:

1. a Composio API key: `COMPOSIO_BYO_API_KEY`, or saved from the Connectors tab
   (`PUT /api/connectors/composio/api-key`, which checks the key with Composio and
   answers 422 "Composio rejected this API key." when it fails);
2. `COMPOSIO_CALLBACK_URL`: this deployment's public OAuth callback.

Auth configs are not set up by hand: `client.auth_config_for` reuses an enabled one
from the key's project or creates a Composio-managed one (see 10.1). No Composio
credential is fetched from xo-swarm-api; the swarm path is gone.

`COMPOSIO_CALLBACK_URL` is **required and has no default**: unset, `_callback_url()`
raises before any network call and `/connect` returns a 422 whose detail names the
variable, which the Connectors tab matches on (`connectErrorText` in
`connectors.js`). Every origin that will connect must be registered as an allowed
callback on the auth configs in the Composio dashboard; miss that and `/connect`
succeeds while the OAuth redirect fails, which surfaces late, in the popup.

Degradation, worth knowing when reading a bug report:

| Missing / broken | Effect |
|---|---|
| no API key (env or file) | action routes answer `409 composio_key_required`; `/toolkits` reports `key_configured: false` with each toolkit `NEEDS_KEY`; the MCP proxy answers 409 `composio_key_required`; the boot sweep installs nothing |
| `COMPOSIO_CALLBACK_URL` | `/connect` 422s naming the variable; everything else works |
| a toolkit the key's project cannot get an auth config for | `/connect` 422s for that toolkit; others work |
| Composio unreachable | the MCP proxy answers 502 `composio_unreachable`; session builds fail with 502 `composio_session_unavailable` |
| `XO_SPACE_ID` | not required: the Composio `user_id` falls back to `xo-space-default` |

### 10.5 State: a local store

Per-tenant state lives on **this pod**, and only here. It sits in the user's config
directory (`~/.config/composio/`, per `connectors/composio/paths.py`) rather than the
checkout, for the same reason `token.json` sits in `~/.quirq/secrets/`, which uninstall keeps: a fresh clone, a
redeploy or an `uninstall` must not take live proxy tokens with it. A store left at the
old `data/composio_*.json` location is moved into place on first access.
`COMPOSIO_STORE_DIR` relocates the store.

| file | holds |
|---|---|
| `api_key.json` (0600) | the saved API key, its fingerprint, and the auth-config ids cached for that key (`byo_key.py`) |
| `sessions.json` (0600) | `version` 5, the `backend` stamp (the live key's fingerprint), the `account_id` (the local `user_id`), this install's Composio session id, and the **plaintext** MCP proxy tokens |
| `action_prefs.json` | disabled actions: only *disabled* slugs, so an action added to a toolkit later defaults to enabled |
| `space_scope.json` | the `space_id` stamp, which toolkits this workspace has turned on, and which connected accounts back them. Formerly `workspace_scope.json`, which is moved here on first access |

All of them are flat: a pod is one space, so there is no user or space level to key on.
Resolving a proxy token reads only this store and needs no network, which is what keeps
`account_for_proxy_token` a set lookup on the MCP hot path (`initialize`, `tools/list`
and *every* `tools/call`). A token this pod cannot place is simply unknown.

The stored session is adopted only when its `backend` stamp matches the live key; a
session from another key cannot be used. A store below v5 (the swarm era, when sessions
lived in the shared org project) is **discarded, not upgraded**. In both cases the proxy
tokens are kept, so agents' MCP URLs survive, while the session id is queued for the boot
sweep (`drain_orphaned_sessions`, best effort: a different key cannot delete it) and the
next write replaces the document. Composio sessions never expire, so nothing else would
clean them up.

**The store does not survive a pod recreation.** The published container mounts no volume,
so losing it loses every agent's proxy token: the next reconcile sweep mints a fresh one
and rewrites every agent's MCP config, and an agent still holding the old URL gets a 401
telling it to restart. Mounting a volume at `COMPOSIO_STORE_DIR` is what avoids that
churn. Locks live under `~/.quirq/.locks/` and are keyed on the store's absolute
path, which is why tests must point `QUIRQ_STATE_ROOT` at a temp dir; see
`tests/test_composio.py`, whose header lists the three isolation traps.

**Scope is pod-local, and therefore not durable.** A rebuilt workspace comes back with
nothing enabled and the user re-picks. That is the safe direction (the alternative is a
workspace silently regaining reach it was never granted).

Identity needs no swarm either: the Composio `user_id` is `byo_key.user_id()`
(`XO_SPACE_ID`, else `xo-space-default`; §10.1).

| MCP proxy case | returns |
|---|---|
| token not in this pod's store, or no token in the URL | 401 `composio_identity_required`: the agent's config is stale; the sweep rewrites it, the agent needs a restart |
| no Composio API key configured | 409 `composio_key_required` |
| no toolkit enabled in this workspace | 409 `composio_no_toolkits_enabled`: not a fault; nobody has turned anything on here |
| session build fails | 502 `composio_session_unavailable` |
| Composio unreachable upstream | 502 `composio_unreachable` |

### 10.6 Multiple connected accounts

An account can hold more than one connection per toolkit (work and personal
Gmail). Two switches, and they are independent:

- **At Composio**: `POST .../{toolkit}/connect` with `allow_multiple: true`
  adds an account instead of replacing the existing one, and `alias` labels it.
  Aliases must be unique per user and toolkit; `service.assert_alias_free`
  checks that before the call so a collision is a 409, not an opaque 502.
- **In the session**: `COMPOSIO_MULTI_ACCOUNT=1` puts a `multi_account` block
  on every session, which is what lets *several* accounts of one toolkit reach
  the agent at once. With it off, `pinned_connected_accounts` pins exactly one
  account per toolkit: the newest active one, matching what Composio would
  pick itself. Pinning two with the flag off is rejected at session creation,
  which is why the cap is enforced here rather than left to the API.

So an extra account connected while the flag is off is stored and visible, but
only the newest one reaches the agent. `/connect` logs that case rather than
refusing it: swapping accounts is a legitimate reason to connect a second one.

`GET .../{toolkit}/accounts` lists them newest-first with `alias`, `pinned` and
`is_default`; `PUT .../{toolkit}/accounts/{id}/alias` sets or clears a label
(a null or empty alias clears it). Both re-sync the session, because the alias
is resolved *inside* the session: an agent passing `account: "work-gmail"`
against a session that has not seen the rename gets nothing.

### 10.7 The UI

`space_ui/js/views/connectors.js` renders the toolkits and the API key panel.
No XO sign-in and no session header are involved: the routes are guarded by
origin (§10.1). The OAuth popup's callback posts back to its opener
with `"*"` as the target origin, so **the listener validates `event.origin`**; the
`…/status?connection_request_id=` poll, not the message, is what decides success.

### 10.8 Connections polling

The Inbox's `connections` feeder is fed by a background poller in
`services/connections/` (routes in
`routers/cowork_agent/bff/connections.py`, four paths under `/api/connections`).
It is core code: no agent names, no adapter imports, and the router imports
only `service.py`.

How the poller reaches the provider: each poll opens one MCP session
(`mcp_client.McpSession`: `initialize` and `notifications/initialized` once), lists its
tools once (`tools/list`), runs every collector's `tools/call` on it, then sends one
best-effort DELETE. A plain MCP server exposes toolkit tools by slug and they are called
directly; Composio's tool-router session exposes only its meta tools, so the poller runs the
slug through `COMPOSIO_MULTI_EXECUTE_TOOL` and unwraps its per-tool result
(`McpSession.execute_tool`). Every `McpError` carries the `stage` that failed and the HTTP
`status` of the answer, and the poller branches on those attributes, never on the message
text. When `initialize` answers HTTP 404 (`stage == "initialize"` and `status == 404`) the
tool-router session behind the cached MCP url is gone upstream: the poller invalidates the session, mints
a fresh entry and retries once. A session that dies mid-poll (a collector's `tools/call`
answers HTTP 404) ends the collector loop: the collectors after it are recorded in
`last_error` as `"<collector>: not attempted, the MCP session died mid-poll"`
(`poller.SESSION_LOST`), none of them is called, and the next poll's handshake replaces the
session. A forced "poll now" waits up to `FORCE_WAIT_S` for the loop's own tick to release
the toolkit lock before answering busy.

**What it reads.** `~/.quirq/connections/<toolkit>/config.json`, written by
`PUT /api/connections/{toolkit}` from the Polling drawer or by hand: `enabled`,
`interval_s` (60 to 86400), `collectors` (ids from `collectors.py`, the read-only
catalog: `gmail` `unread` and `inbox`, `googlecalendar` `upcoming`, `notion`
`recent_pages`, `slack` `recent`, `telegram` `updates`; every other toolkit has
an empty list). `googlecalendar` `upcoming` reads every calendar in the
account's list in one call (`GOOGLECALENDAR_EVENTS_LIST_ALL_CALENDARS`): a
`primary`-only read misses shared and secondary calendars, which is where most
people keep the events they expect to see. A calendar that fails inside that
otherwise successful answer is reported in `last_error` (the spec's
`warn_keys`) while the other calendars' events still land. The poller never
creates a folder on its own and never polls a toolkit without a `config.json`.
Composio's model-facing error texts ("No active connection found ... call
COMPOSIO_MANAGE_CONNECTIONS", "[Session Restriction]", a provider's quota
message) are reworded for a person before they reach `last_error`
(`poller.humanize_error`), and an error object is reduced to its `message`
(`mcp_client.error_text`), so the card and the Inbox say "reconnect it from
the Connectors tab" rather than printing a JSON blob. Every collector's `tools/call` goes over the
same Composio MCP upstream the agent proxy uses, on the one session per poll
described above: the entry comes from
`composio_service.build_mcp_server_entry(user_id)` and the session is
`mcp_client.McpSession` (the module's one-shot `call_tool`, `list_tools` and
`execute_tool` wrappers open and close a session of their own per call).

**Where it writes.** Only inside that toolkit's folder, every write under
`flock.locked`: `state.json` (`last_poll_at`, `last_ok_at`, `last_error`, the
newest 500 seen keys per collector, `events_total`) and `events.jsonl` (one line
per new item: `ts`, `type`, `key`, `title`, `body`, `url`, `toolkit`; rotated at
2 MB, three rotations kept). Dedup is by seen key only; there is no timestamp
floor in the poller. The Inbox feeder applies its own 24 hour bootstrap floor
and reads only the live file, so `events_total` can exceed what Inbox shows.

**How it degrades.** Every failure is recorded, never raised. No Composio API key
(`byo_key.configured()` is false) records
`last_error` "add your Composio API key to activate connections" and stamps `last_poll_at`
but not `last_ok_at`; a toolkit missing from `space_scope.enabled_toolkits()`
records "<toolkit> is not turned on in this workspace"; a collector the upstream
rejects records "<collector>: <message>" while the other collectors still run.
Neither path writes `events.jsonl`. `last_error` is at most 300 chars and is
built from status codes and body snippets only, never from headers. The loop
itself is switched off with `XO_CONNECTIONS_POLL_ENABLED=false` (started in the
lifespan block right after the GitHub poller in `server.py`; `Poll now` still
works); `XO_CONNECTIONS_POLL_TICK_S` (default 30, minimum 5) is how often it
looks for connections whose interval has elapsed. `POST
/api/connections/{toolkit}/poll` runs the same `poll_connection(force=True)`
under the same per-toolkit lock, so a tick and a manual poll never run one
toolkit twice; the second caller reports `busy`.

Tests: `tests/test_connections_{store,collectors,mcp_client,poller,bff}.py`,
`tests/test_inbox_feeders_issues_connections.py`,
`tests/test_space_connections.py`, `tests/test_connections_docs.py`. All
hermetic: `QUIRQ_STATE_ROOT` patched to a temp dir, `httpx.MockTransport` for
the MCP client, identity and scope patched on the poller module.

---

## 11. The Space Inbox

`services/inbox/` (routes in `routers/cowork_agent/bff/inbox.py`) keeps
`~/.quirq/inbox/inbox.json`: one machine-local file of what arrived in the workspace,
its seen/done state and the feeder cursors. Core code and a property of the
Space (§7). The user-facing description (item shape, the feeder table,
hand-editing) is `space_ui/README.md` "Inbox tab"; what follows is the
engineering contract.

**Routes.** `GET /api/inbox?status=open|done|all&limit=N`, `POST /api/inbox`,
`PATCH /api/inbox` (`{ids, status}`: 1 to 500 ids in one locked write, answering
`{updated, missing}`; `updated` counts items whose status changed and `missing`
lists malformed or absent ids in request order, so the call is idempotent),
`PATCH /api/inbox/{item_id}` (`{status}`) and `DELETE /api/inbox/{item_id}`
(idempotent). Bodies are strict (`ForbidExtra`): an unknown key, a missing
`title`, or `ids` that is not a list of strings is a 422 from pydantic, and so
is `limit` outside 1..500. The service's own 400s are `invalid_value` (an empty
or overlong title, body, kind, source or url; an empty or oversized `ids`),
`invalid_project_id`, `invalid_link` and `invalid_status`; a malformed or
absent item id is 404 `item_not_found`. `InboxError` is a `ServiceError`,
mapped by `bff/errors.http_error`.

**Ingest.** `service.refresh()` runs the enabled feeders (all their I/O outside
the lock) and applies the results in one `store.modify` read-modify-write.
Every `GET /api/inbox` calls it first. The throttle (`INGEST_MIN_INTERVAL_S`,
5 s per process) is stamped as soon as a run reaches the feeders, whether or
not a feeder or the write then fails, so a persistently failing feeder is
retried once per interval rather than on every read. A forced refresh ignores
the throttle: `services.connections.service.poll_now` awaits the listener
`inbox.service` registered with `register_new_events_listener` whenever a poll
collected something, so the Inbox tab's reload right after "Poll now" sees the
new events.

**Auto-close and `auto_closed`.** The `todos` and `issues` feeders report the
keys they still watch; `store.close_missing` sets every item under that key
prefix they no longer report to `done` and flags it `"auto_closed": true`.
When the key is reported again (an issue reopened, a todo blocked again)
`store.upsert_many` puts the item back to `new`, drops the flag and takes the
reported `ts`, so it sorts to the top like a new item. A status a person sets
(single or batch PATCH, `store.set_status`) always drops the flag, so a
person's own `done` is never undone by a feeder. The flag survives a hand edit
only as the literal `true`; the schema is
`services/cowork_agent/visualizer/schema/inbox.schema.json`.

Tests: `tests/test_inbox_{store,bff,docs}.py`,
`tests/test_inbox_feeders_issues_connections.py`, `tests/test_space_inbox.py`.

## 12. Terminals

A person can open a real shell from the browser: in a project's folder (or a
folder inside it, such as a thread's worktree), or in the projects root for
the workspace. Routes are `routers/cowork_agent/terminal.py`
(`/api/terminal/*`), the logic is the Space package `services/terminal/` (a
person uses it, not just an agent), and the process primitive is
`utils.commands.spawn_pty`.

- **Kept alive, tracked.** A terminal lives in this server process, not in a
  tab. Browsers attach over a WebSocket and detach when the tab closes; the
  shell keeps running and the last 256 KiB of output are kept, so the next
  attach shows where it was. `GET /api/terminal/sessions` lists them (name,
  project, status, viewers, the program in the foreground, when an unwatched
  one will be closed); `PATCH` renames, `DELETE` hangs up everything started
  in it. Terminals end when the server stops: the lifespan's shutdown hangs
  up each one and everything started in it (a killed process leaves that to
  the kernel's hangup, which not every shell passes on to its background
  jobs). So the registry is in memory and the server must run as one process.
- **Who may open one is the whole security story.** A terminal can do anything
  the server's user can, including reading the server's own environment. So:
  on unless `QUIRQ_TERMINAL_ENABLED` turns it off; every change is a localhost write
  (`is_local_mutation`, after `BrowserWriteGuard`); the WebSocket is checked
  on its own by `browser_guard.websocket_allowed` (a handshake is a GET, and
  browsers apply no CORS to WebSockets) and must present a single-use 30 s
  ticket from one of those writes as its first message, never in the URL,
  which servers log. In Coder, keep every app that reaches this server or
  xo-coworker at sharing level owner.
- **On by default, a deliberate exception to section 9's cloud-safe rule.**
  The gate never decides who may run commands; the access checks above do,
  and whoever passes them can already run any command through Jobs
  (`/api/schedules`, same `is_local_mutation` check). Off-by-default would add
  a step, not protection. What does matter: behind Coder, every app that
  reaches this server stays at sharing level owner (the same is true for
  Jobs). `QUIRQ_TERMINAL_ENABLED=0` turns terminals off.
- **The environment** is the server's, minus what belongs to the server
  process (`XO_API_KEY`, `PORT`, `HOST`, its virtualenv): hygiene, not a
  boundary, chosen so `git push` and the agent CLIs work as in Coder's own
  terminal.
- **The event loop is shared**, so output is read at most every 10 ms under a
  budget (2 MB/s watched, 256 KB/s unwatched): a flooding program is slowed,
  not allowed to spin the loop. One reader fills the kept output and each
  viewer reads it at its own pace; one that falls behind gets a `resync`.

The WebSocket protocol is in the router's docstring. Tests:
`tests/test_pty_process.py` (asyncio and uvloop), `tests/test_terminal_service.py`,
`tests/test_terminal_api.py` (a real uvicorn server).

## 13. Releases

Versions are annotated SemVer tags on `main`, cut by hand when the maintainers
decide, after validation on `development`; not every merge is a release. Installs
follow the `main` tip, not the latest tag. The runbook, the numbering rules and the hotfix flow are in
[RELEASING.md](RELEASING.md).

---

## 14. Founder control and paid usage

Stop, pause, resume and paid usage are the founder's (`storm/control/founder.py`,
routes in `routers/cowork_agent/storm/intent.py`). Nothing in normal work calls
them, and no agent tool does. Until the founder has a credential of their own,
changes come only from this machine (`403 not_local`), like Space's other
control routes. Space UI has no Stop, pause or paid controls; coworker is
PRs / finder / versions / updates, not a paid UI.

| Call | Effect |
|---|---|
| `GET /api/chat/intent` | live intents, plus each pool's effective paid mode |
| `POST /api/chat/intent/stop` | stop the scope until resumed (queued wakes dropped, review items withdrawn, live sessions halted) |
| `POST /api/chat/intent/pause` | same halt, but queued wakes and review items stay |
| `POST /api/chat/intent/resume` | lift the stop or pause; admission then runs |
| `POST /api/chat/intent/paid` | paid mode `never`, `ask` or `always` for the Space (`scope_id` `''`) or one pool; `value` null lifts a pool so it follows the Space |

`scope` is `space`, `chat`, `coordinator`, `thread` (`<chat_id>/<ts>`) or
`session`. The founder's own message lifts a stop or pause on exactly the
scope it was written to; a broader hold still applies.

Default paid mode is `never` (no intent row). `PAID_THRESHOLD` is 1.0: under
`never` and `ask` an account that can go paid is held only once a window is
used up (100 %), and always while paid usage is in use. Unknown usage is a
hold (`paid_unknown`), not "fine". Under `ask` each hold is one question per
window (Continue lifts it, Wait keeps it until reset) and does not change the
mode. Under `always` nothing is held for paid usage. Facts come from
`GET /api/advisory`. `why_not` on runtime health names `Pool.reason`
(for example "held at the paid-usage threshold"), not the raw pool state.

---

## 15. xo-doctor

`GET /api/doctor` (`services/doctor/`, `routers/cowork_agent/doctor.py`) runs
every check with error isolation and returns one report. Concurrent callers
share the in-flight run; a caller that waits more than 60 s gets
`503 doctor_timeout` while the run continues. Space UI shows it under
Setup → Server → Technical details (`quirq.js`).

`CHECKS` in `doctor/run.py`, in report order:

`roots`, `disk`, `read`, `content`, `history`, `perms`, `space`, `projects`,
`runtime`, `tmp`, `layout`, `legacy`, `watcher`, `components`, `connections`,
`github`, `scheduler`, `usage`, `relay`, `growth`.

The one mutation is
`POST /api/doctor/runtime-leftovers/{key}/move-aside` (JSON, same origin).
It is refused when the folder is still a live project's earlier history
(`409 doctor_identity_lost`), when a project uses it now
(`doctor_not_leftover`), when it was written in the last 10 minutes
(`doctor_too_recent`), or when identity cannot be placed. It never copies
across filesystems (EXDEV).

Log shape is not a `CHECKS` entry. `services/upkeep/` asks Doctor's
`storage_shape` once a day and starts a low-priority repair only when it is
needed. The repair packs and dedupes; it deletes no log content and touches
only `engine/turns/` and `inbox/activity/archive/`.

---

## 16. Remote Control

Adapter-owned (`remote_control` capability). Core
`routers/cowork_agent/remote_control.py` mounts the same routes on
`/api/remote-control/*` (the Space's agent) and on
`/api/chat/runtimes/{name}/remote-control/*`. Claude Code and Codex ship it;
the others 404.

| Call | Effect |
|---|---|
| `GET /api/remote-control/status` | running or not, connect link or pairing state |
| `POST /api/remote-control/start` | start the local session (`name` optional) |
| `POST /api/remote-control/stop` | hang it up |
| `POST /api/remote-control/pair` | Codex: mint pairing codes (credentials; never logged) |
| `POST /api/remote-control/pair/status` | whether a code was claimed (codes in the body, never the URL) |

Claude Code runs `claude remote-control` with cwd `XO_RC_DIR` (default `~`),
native login only: token env vars are stripped and
`~/.claude/.credentials.json` is required. Codex starts the app-server
daemon; `start`/`stop` may outlast the HTTP request
(`RESPONSE_WAIT_SECONDS` 20, then `pending`; `status` follows). Space UI
has no Remote Control button.

---

## 17. Every runtime on every Space

A runtime (a manifest with `boot_rank`) is available on every Space, not only
when it is `AGENT_NAME`. Core routers load its capability per call for the
Space's agent on the old URL and for any runtime under
`/api/chat/runtimes/{name}/` (`runtime_lifecycle/`: install, sign-in, update;
`cli_installed()` is the one lookup the card, Storm, sign-in and remote
control share).

`AGENT_NAME` still chooses the Space's agent (exceptions own chat; a runtime
named there only seeds the preferred runtime). `AGENT_NAMES` is a JSON list
of extra runtimes boot installs and sets up, one at a time after the named
agent, and never decides who answers. A name that is no runtime's is left
out. `default_runtime()`: the Space setting, then `AGENT_NAME` /
`DEFAULT_AGENT`, then the first installed runtime by `boot_rank`, else
Claude Code.

Five storm runtimes today: Claude Code, Codex (app-server per session;
oneshot titles still its `exec` CLI), Antigravity (installed through
Google's own installer), Grok Build (ACP; plan usage stays in that app),
OpenCode (ACP, local model servers, XO plugin and gate). Three exceptions
keep today's `{stream_id}` path: OpenClaw, Hermes, Grok Bot.

---

## 18. Usage telemetry

`services/telemetry/` is the one usage store. Each runtime's
`adapters/<name>/usage/` says where its files live and how they count;
the service ingests them into `<state>/usage/telemetry.db` (background loop
every 30 s, first reader waits for the initial pass). `/api/usage` and the
Agents Sessions view read this store, not the watcher. A CLI the installer
put outside `PATH` is found through the runtime's lifecycle
(`cli_installed()`), so usage and remote-control routes no longer answer
`409 not_installed` for that case.

---

## 19. Skills: inventory, catalog, GitHub sources

A project's loaded skills are read where each installed runtime looks
(`GET /api/xo-projects/{id}/skills`, `skill_inventory`). The optional
`skill_roots` capability supplies `LABEL` and `roots(project)`; without it
the listing is `<home_dir>/skills` only (`project_skills: false`). A skill is
`<root>/<folder>/SKILL.md` (one level, no dot-folders). Only `name` and
`description` leave the front matter; the body never leaves the server.
Bounds: 200 folders per root, 64 KiB per file, 2000 rows. Nothing is cached.

Install has two sources (`routers/cowork_agent/skills.py`):

| Call | Effect |
|---|---|
| `GET /api/skills/catalog` | bundled skills from `config/skills/catalog.json` (name, description, step count, timeout, scopes). Command text is not returned. |
| `POST /api/skills/install` `{name, project?}` | run that catalog entry's server-defined commands. Failed-step output stays in the server log. |
| `POST /api/skills/sources/preview` `{repo, ref?}` | shallow-clone a github.com repo (`services.git_clone`: no hooks, no submodules, no LFS) into `<state>/skills/previews/<id>/` and list `SKILL.md` up to three folders deep, pinned to the commit. |
| `POST /api/skills/install` `{preview_id, skills, project?, replace?}` | copy the chosen folders from that same clone. |

`project` writes into the project's `.agents/skills`; otherwise
`~/.agents/skills`. Either way each skill is linked into every installed
runtime. A preview lasts 15 minutes (50 MB, one at a time). Nothing from the
repo runs: no install script, no `npx`. Provenance is
`<state>/skills/sources.json`. `GET /api/skills` in `misc.py` is a separate
stub and stays untouched.
