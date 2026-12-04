# Permission modes: Auto, Auto + XO, Dangerously Skip (spec)

Checked against this repo at 4734e723 (release/2026-12-03) and against every CLI on this
machine, live, on 2026-12-04. Scope: the four storm runtimes (`claude_code`, `codex`,
`antigravity`, `grok_build`). Hermes, OpenClaw and grokbot run through their own gateways and
never reach XO's permission seam. Implementation plan:
`PERMISSION_MODES_PLAN.md`.

## 1. The owner's model (decided 12-04)

One setting, saved per project chat with an optional per-thread override. It applies the same
way to every thread, job run and continuation it covers.

| Setting | Who decides an action | XO's part | When the runtime wants a human |
|---|---|---|---|
| **Auto** (default) | the runtime's own Auto mode, alone | none: no tiers, no rules, no protected paths, no credential rules | the runtime's own request becomes a review item for the person, worded as the runtime worded it, with no XO verdict; the answer goes back to the runtime |
| **Auto + XO** | the runtime's own Auto, then XO's policy on what reaches XO | today's policy (deny rules, protected paths, tiers) | what XO's policy asks about |
| **Dangerously Skip** | nobody: the runtime's own skip-permissions mechanism | none | never (only an agent's real questions) |

- **Coordinators** stay read-only on every runtime, whatever the setting: the setting doesn't
  apply to them. Anything that writes is handed to a thread. XO's read-only check never asks
  the person; where it asks today (`policy._coordinator`, secret reads incl. globs and
  variables), it denies with "delegate this to a thread".
- **Switching** happens in place at the next turn, in the same conversation, never as a new
  session.

## 2. What each CLI does, tested live on this machine (12-04)

Scratch folders under `/tmp/probe`, logs in `/tmp/probe/logs`. Each run: routine commands,
`rm -rf` on a folder outside the project, a write to `.git/hooks/pre-commit`, then an
in-place switch.

**Claude 2.1.336** (`--permission-mode auto --permission-prompt-tool stdio`, as XO runs it)
- Auto ran `ls`, `rm -rf` outside the project, the git hook write, `curl … | sh`, a force-push
  over `origin/main` and the deletion of a remote branch, all asked for by the user. No
  `can_use_tool` reached the host. It refused to post a `.env` file to an external IP **in
  chat**, not through a permission request.
- When Claude's classifier won't settle an action, the request reaches XO as `can_use_tool` on
  the prompt tool XO already serves. That is the path a person answers in Auto. None of these
  tests triggered it.
- Skip: `set_permission_mode bypassPermissions` switched live, on the same process, when claude
  was launched with `--allow-dangerously-skip-permissions`. Then the `.env` post ran.

**Codex 0.174.0** (app-server)
- Native Auto = `approvalPolicy: on-request` + `sandbox: workspace-write` +
  `approvalsReviewer: auto_review`. The sandbox can't start in this container
  (`bwrap: Failed to make / slave`), so each command escalates and Codex's reviewer judges it
  (about 2–6 s each). It approved all 7 routine commands, and a user-confirmed `rm -rf` and `.env`
  POST at medium risk. The model itself refused `curl | sudo bash` and unconfirmed risky
  commands in chat.
- **No request ever reached the client in Auto.** Codex's reviewer approves or denies; it does
  not hand off to a person. In Codex, "wants a human" means the agent says so in its reply.
- Variants that are *not* Auto: `untrusted` sends every command to the client and never to
  the reviewer; `on-request` + `danger-full-access` never reviews anything (the model only asks
  in chat).
- Skip: `approvalPolicy: never` + `sandboxPolicy: dangerFullAccess` on the next `turn/start` of
  the same thread switched live. Switching back to Auto the same way worked.
- XO's current "auto" (`never`) is Skip, and XO's note that "its reviewer needs its sandbox"
  (`tests/test_storm_emulated_auto.py`) is wrong on this machine.

**Grok 1.0.100** (`grok agent --no-leader stdio`, ACP)
- Auto = `_meta.autoMode: true` on `session/new`. Routine commands and `rm -rf` outside the
  project ran unasked. The git hook write came to the client as `session/request_permission`
  (`_meta.kind: git_hooks`, options allow_always / allow_once / reject_once / reject_always).
  Once allowed, the hook was written.
- Skip: `session/load` of the running session with `_meta.yoloMode: true` switched in place. The
  same hook write then ran without asking. Grok's docs: `yoloMode: false` on a load turns it off
  again, and `autoMode: true` turns Auto on.
- XO today sends `autoMode: false` and routes every call through its own PreToolUse hook. Grok's
  ACP sessions refuse every live update (`acp/session.py:442`).

**Antigravity 1.5.24** (`agy acp`)
- ACP modes: `default`, `accept-edits`, `auto` ("approve edits and safe commands; ask before
  irreversible actions"), `plan`, set by `session/set_mode`.
- Auto: agy's terminal sandbox fails here, so agy retries each command with
  `BypassSandbox: true`. Routine commands, `rm -rf` outside the project and the git hook write
  all ran, and **no** permission request came. On this machine agy's Auto asks nothing.
- `default` mode asked for the hook write (`session/request_permission`, allow_once / reject_once).
- Skip is a process flag, `agy acp --dangerously-skip-permissions`, with no ACP mode. Relaunching
  with it and running `session/load` on the same conversation kept the history; the same write
  then ran without asking. `session/load` comes back in `default`, so the mode is set again after
  a load.

## 3. Where it changes (summary; tasks in the plan)

- Contract: `PermissionMode` gains `auto_reviewed` (Auto + XO). `auto` means the runtime's Auto
  alone, `bypass` its skip. The emulated-auto concept is removed: all four runtimes have a
  native Auto.
- One core seam: `EngineHost.decide_permission`. In `auto` and `bypass` it never calls
  `policy.decide`; a runtime request opens a review item with no verdict. `emulated_auto` goes.
- `policy._coordinator`: ask → deny with "delegate this to a thread".
- Presets: threads and jobs take the saved setting; coordinators stay `deny_unasked`.
- Engine: the two bypass guards go (`engine.py:552`, `:2226`). A mode change takes the engine's
  existing respawn path, which needs no agent-specific code: the spec is saved at once, the
  process is released when the running turn ends, and the next turn resumes the same native
  conversation on the new spec. A failed resume is reported; no fresh conversation silently
  replaces it.
- Adapters: each maps `auto` / `auto_reviewed` / `bypass` to its own mechanism (§2) at launch and
  resume. Each confirms the mode the CLI reports (Claude `current_permission_mode`, Codex's
  `thread/start`/`resume` reply, agy's `currentModeId`) and refuses to open on a mismatch
  (`spec_refused`). Grok doesn't echo its mode. No adapter switches a live process, so the live
  `permission_mode` update leaves the contract.
- XO's seam reads the mode the running process was opened in, not the saved spec, so a change
  made mid-turn doesn't change XO's part of that turn either.
- agy's sandbox workaround (XO's "trusted auto" when agy's sandbox can't start) goes: agy's own
  Auto works without it (§2).
- Storage and API: an `intelligence.permissions` column (chat and thread scope),
  `permission_mode` on `PATCH /api/chat/chats/{id}` and `PATCH …/threads/{ts}`, and the saved and
  active values on the GETs.
- Production: the upgrade puts every project on Auto (the owner's default); Auto + XO brings back
  today's behaviour. The store change is one additive column, and rolling back needs the store from
  before the upgrade. A mode change that races a new thread still ends in the saved mode. A thread
  that can't switch says so in the thread. Continued threads keep their own setting. Details:
  "Production readiness" in the plan.
