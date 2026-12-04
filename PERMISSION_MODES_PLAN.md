# Permission Modes (Auto, Auto + XO, Dangerously Skip) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every project thread, job run and continuation runs in the permission mode its project (or the thread itself) chose: **Auto** (default), **Auto + XO** or **Dangerously Skip**. Each runtime uses its own native mechanism for that mode. A change takes effect when the running turn ends, on the same conversation. Coordinators stay read-only and never ask the person.

**Architecture:** Each layer gets one fix at its root, and each concern lives in one place.
1. The contract names the three modes.
2. One core seam (`EngineHost.decide_permission`) decides whether XO's policy runs at all.
3. A mode change uses the engine's existing respawn. When the turn ends, the process is released, and the next turn resumes the same conversation on the new spec (`storm/engine/engine.py:1868-1877`). So no adapter switches a live process; each adapter only maps a mode at launch, and confirms the mode the CLI actually started in.
4. The saved setting lives in the existing `intelligence` table, at chat and thread scope.

**Tech Stack:** Python 3.14, FastAPI, SQLite. Tests run with `venv/bin/python -m pytest`.

**Spec:** `PERMISSION_MODES_DESIGN.md` (repo root). It holds the owner's decisions and the live CLI findings of 2026-12-04. Read §1 and §2 before starting.

## Builder rules (read before every task)

- Do exactly the task in front of you. Don't refactor, rename or "improve" anything a task doesn't name.
- No agent name (`claude`, `codex`, `grok`, `agy`, `antigravity`, `openclaw`, `hermes`) in core code. Per-runtime code goes only in `services/cowork_agent/adapters/<name>/`. `services/cowork_agent/acp/` is shared and agent-neutral.
- Out of scope, do not touch: Hermes, OpenClaw and grokbot; sub-agents; CLI version checks; coordinators' tool sets; plain chat's API (it keeps its per-request `permission_mode`).
- Don't change any existing API field, path or response key. Only add the fields Task 8 names.
- Don't add environment variables, feature flags or config files.
- Each task ends green on its own tests plus the existing test files it names. Commit at the end of each task with the message given.
- If code at a cited line doesn't match the plan, stop and report. Don't guess.

## Global Constraints

- Contract mode values: `"auto"` is the runtime's own Auto, alone. `"auto_reviewed"` is the runtime's own Auto plus XO's policy on what reaches XO. `"bypass"` is the runtime's own skip.
- Saved and API values, exactly: `"auto" | "auto_xo" | "skip"`. Default `"auto"`. Mapping `auto→auto`, `auto_xo→auto_reviewed`, `skip→bypass`, defined once as `SETTING_TO_MODE` in `services/cowork_agent/storm/presets/common.py`.
- `REVIEWED_BY_HOST = frozenset({"ask", "accept_edits", "plan", "deny_unasked", "auto_reviewed"})`, defined once in `services/cowork_agent/adapters/contract.py`.
- In `auto` and `bypass`, XO applies nothing: no tiers, rules, protected paths or credential rules. A permission request the CLI itself raises goes to the person as a review item with options exactly `allow_once` and `deny`.
- Coordinators (workspace and project) always run `deny_unasked`, whatever the setting.
- A mode change never interrupts a running turn. It applies at the turn's end, on the same native conversation.
- If a CLI reports a different mode from the one asked for, the session fails to open with `RuntimeFailure("spec_refused", …)`, a message naming both modes. Never run in the wrong mode.
- `CONTRACT_VERSION` `"1.2"` → `"1.3"`. `SCHEMA_VERSION` `9` → `10`.
- Per-CLI mechanisms, verified live on 12-04 (spec §2), used exactly:

| Mode | Claude | Codex (thread/start, thread/resume, turn/start) | Grok (ACP `_meta` on session/new and session/load) | Antigravity |
|---|---|---|---|---|
| `auto` | `--permission-mode auto`, no credential ask rules | `approvalPolicy "on-request"`, sandbox `workspace-write` (turn: `{"type":"workspaceWrite"}`), `approvalsReviewer "auto_review"` | `{"autoMode": true, "yoloMode": false}`, XO's hook allows without asking XO | ACP `session/set_mode auto` (print mode: `--mode auto`); XO's hook answers `{"decision":"ask"}` (defer to agy) |
| `auto_reviewed` | `--permission-mode auto` + credential ask rules | same as `auto` | same `_meta`; XO's hook asks XO | `set_mode auto`; XO's hook runs XO's checks, then defers |
| `bypass` | `--permission-mode bypassPermissions`, no credential ask rules | `approvalPolicy "never"`, sandbox `danger-full-access` (turn: `{"type":"dangerFullAccess"}`), `approvalsReviewer "user"` (always sent: on `thread/resume` Codex keeps the previous reviewer unless told, seen live 12-04) | `{"autoMode": false, "yoloMode": true}`, XO's hook allows | launch flag `--dangerously-skip-permissions` (ACP and print), `set_mode default`; XO's hook answers `{"decision":"auto_approve"}` |
| reviewed explicit (`ask`, `accept_edits`, `plan`, `deny_unasked`) | unchanged | `approvalPolicy "untrusted"`, `danger-full-access`, `approvalsReviewer "user"` | unchanged | unchanged |

## Production readiness (decided; the tasks implement each line)

- **Upgrade changes behaviour, by the owner's decision.** Every existing project starts on Auto: XO's policy stops judging threads that ran under it before. Claude threads used to run Claude's Auto plus XO's policy; Codex ran `never`. The PR description says so in its first line, with how to get the old behaviour back: set the project to Auto + XO.
- **Store migration:** additive, nullable, one `ALTER TABLE`. It runs in XO's existing checked migration, in one transaction (`db.py:330-347`), and needs no backfill. **Rollback:** an older build refuses a v10 store (`db.py:559`), so rolling back the code means restoring the store from before the upgrade. The PR description says this.
- **Audit:**
  - Who set a mode, and when: `intelligence.set_by`/`set_at`.
  - Each session's change: the engine's existing `session` event with `reason "updated"` and `permission_mode`.
  - Each change also gets one log line. No secrets in either.
- **Fail closed, never silent:**
  - A CLI in the wrong mode refuses to open (`spec_refused`).
  - A resume that fails after a switch is reported (Task 2).
  - A thread that couldn't switch says so in the thread (Task 8).
  - XO's decision seam still denies on any internal error (`HOST_ERROR`), unchanged.
- **Concurrency:**
  - A change applies under each session's own lock (`engine.update`), at the turn's end.
  - A change racing a new thread converges (Task 8).
  - Two changes racing each other: the last write wins in the store, and each `engine.update` saves the spec it was given. Since `_apply_permissions` reads the saved value after its own write, the last one also wins on every thread.
- **Authorisation:** the same routes and auth as the project's other settings. No new route, no new permission.
- **No new moving parts:** no env vars, flags, background loops or config files.

## Review Focus

1. A thread with no override follows the project's setting when the setting changes while the thread is live; a thread with its own override doesn't. Test in Task 8: `test_chat_mode_change_reaches_live_threads_without_override`.
2. A mode change during a running turn doesn't touch that turn: not the CLI's mode, and not XO's part either. The saved spec changes at once (`engine.py:834` sets `live.spec`), so XO's seam must read the mode the process was opened in (`LiveSession.opened_mode`), never `live.spec`. Tests: Task 2 `test_mode_change_respawns_at_turn_end_same_native_id`; Task 3 `test_mid_turn_change_keeps_the_turns_policy`.
3. A coordinator stays `deny_unasked` when the project is set to Skip. Test in Task 4: `test_coordinator_ignores_project_mode`.
4. A runtime request in `auto` produces an item with options exactly `allow_once` and `deny`. Test in Task 3: `test_auto_request_item_has_plain_options`.
5. A failed resume after a mode change is visible, not silent: no fresh conversation starts in its place. Test in Task 2: `test_mode_change_resume_failure_is_reported`.

---

### Task 1: Contract: name the modes; drop live mode updates

**Files:**
- Modify: `services/cowork_agent/adapters/contract.py`: `:44` `CONTRACT_VERSION = "1.3"`; `:55` add `"auto_reviewed"` to `PermissionMode`; add `REVIEWED_BY_HOST` under it; `:91-100` `PermissionPolicy` docstring; `:821-822` remove `permission_mode` from `Session.update`.
- Test: `tests/test_contract_modes.py` (new).

**Interfaces:**
- Produces: `PermissionMode` with 7 values; `REVIEWED_BY_HOST`; `Session.update(*, model=None, effort=None) -> SupportReport`.

- [ ] Step 1: Write `test_modes`. Assert `"auto_reviewed" in get_args(PermissionMode)`, `REVIEWED_BY_HOST == {"ask","accept_edits","plan","deny_unasked","auto_reviewed"}` and `CONTRACT_VERSION == "1.3"`. Write `test_update_takes_no_mode`: `"permission_mode" not in inspect.signature(Session.update).parameters`.
- [ ] Step 2: Run `venv/bin/python -m pytest tests/test_contract_modes.py -v`. Expected: FAIL.
- [ ] Step 3: Implement. The `PermissionPolicy` docstring says: "`auto`: the CLI's own Auto decides; only the CLI's own requests reach the host. `auto_reviewed`: the CLI's own Auto, then XO's policy on what reaches the host. `bypass`: the CLI's own skip."
- [ ] Step 4: Run the test. Expected: PASS. Adapters still accept a `permission_mode` keyword; Tasks 5–7 remove it.
- [ ] Step 5: Commit `contract: name Auto, Auto + XO and Skip; mode changes aren't live updates (1.3)`.

### Task 2: Engine: a mode change respawns at the turn's end

**Files:**
- Modify: `services/cowork_agent/storm/engine/engine.py`:
  - `:769-848` (`update`): `permission_mode` no longer needs `update.permission_mode` (drop it from the gate loop at `:784-788`). It is never passed to `live.update`. When it changes and the session is live, set `live.respawn = True`, the same path a cleared override takes at `:819-822`. Save the spec as now.
  - `:540-553`: remove `allow_bypass` and its refusal.
  - `:2224-2227` (`_validate`): remove "Only a session created in bypass mode may use it"; keep the `modes` check.
- Modify: every caller passing `allow_bypass=` (`grep -rn allow_bypass services routers`).
- Modify: `services/cowork_agent/storm/engine/session.py:216-240` (`LiveSession.__init__`): add `self.opened_mode: c.PermissionMode | None = None`. In `attach` (`:348-372`), right after `runtime.open(...)` succeeds, set `self.opened_mode = spec.permissions.mode` (the spec actually opened). This is the mode the running process is in; `live.spec` is the saved one and may be newer.
- Modify: `services/cowork_agent/storm/engine/session.py:363-371` (`attach`): the existing fallback that drops `resume` must not run for a respawn after `updated`. It applies only while `records.native_never_submitted(...)` is true, which a used thread never is. Confirm that with the test below; change code only if the test shows otherwise.
- Test: `tests/test_storm_engine.py` (add), using `tests/storm_engine_kit.py`.

**Interfaces:**
- Consumes: Task 1.
- Produces: `Engine.update(session_id, permission_mode=...)`. It changes the saved spec now and the process at the turn's end.

- [ ] Step 1: Write the tests:
  - `test_mode_change_respawns_at_turn_end_same_native_id`: start a turn; while it runs, `update(sid, permission_mode="bypass")`. Assert the running process still has the old spec until the turn ends. After it ends, the next turn's `open()` gets `spec.permissions.mode == "bypass"` and `spec.resume == <old native_id>`.
  - `test_mode_change_when_idle_applies_next_turn`: same, from idle.
  - `test_opened_mode_is_the_running_mode`: after a mid-turn `update(permission_mode="bypass")` from `auto`, `live.spec.permissions.mode == "bypass"` and `live.opened_mode == "auto"` until the respawn; after it, both are `"bypass"`.
  - `test_update_to_bypass_allowed`: no `mode_refused` / `spec_refused` for a session created in `auto`.
  - `test_mode_change_resume_failure_is_reported`: the fake runtime raises `RuntimeFailure("session_not_found")` on the resumed open of a used thread. The session fails with that code; no `open()` without `resume` follows.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run `tests/test_storm_engine.py tests/test_storm_engine_routes.py tests/test_storm_plain_chat.py`. Expected: PASS. Plain chat's `PATCH /api/chat/sessions/{id}` now changes mode by respawn too; its response shape is unchanged.
- [ ] Step 5: Commit `storm: a permission mode change applies at the turn's end, on the same conversation`.

### Task 3: One decision seam: XO's policy runs only in reviewed modes

**Files:**
- Modify: `services/cowork_agent/storm/engine/session.py:1167-1195` (`decide_permission`): read `live.opened_mode` (Task 2), never `live.spec`. If the mode isn't in `REVIEWED_BY_HOST`, skip `policy.decide` and hold `Ask(kind="permission", verdict=None, …)`. Delete `emulated_auto` (`:1295-1316`) and its call at `:1182`.
- Modify: `services/cowork_agent/storm/review/queue.py:274-292` (`_permission`): with `ask.verdict is None`, `risk=None`, `risk_reasons=()`, options from `permission_options(..., tier=None, assessment=None, ...)`.
- Modify: `services/cowork_agent/storm/review/items.py:103` (`permission_options`): with `tier is None`, return exactly the existing allow-once and deny options, in that order.
- Delete: `tests/test_storm_emulated_auto.py`.
- Test: `tests/test_storm_permission_modes.py` (new).

**Interfaces:**
- Consumes: `REVIEWED_BY_HOST`.

- [ ] Step 1: Write the tests:
  - `test_auto_request_skips_policy`: with `policy.decide` patched to raise, a request in `auto` opens an item and returns the person's answer.
  - `test_auto_request_item_has_plain_options`: the option ids are exactly `["allow_once", "deny"]` (use the existing ids from `items.py`) and `risk is None`.
  - `test_bypass_request_skips_policy`.
  - `test_auto_reviewed_uses_policy`: a protected-path write is denied, with no item.
  - `test_mid_turn_change_keeps_the_turns_policy`: opened in `auto_reviewed`, then `update(permission_mode="auto")` mid-turn. A protected-path write in the same turn is still denied by the policy.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run `tests/test_storm_permission_modes.py tests/test_storm_policy.py tests/test_storm_engine.py` and the review tests (`grep -l review_items tests/test_storm_*.py`). Expected: PASS.
- [ ] Step 5: Commit `storm: XO's policy runs only in reviewed modes; drop emulated auto`.

### Task 4: Coordinators never ask; presets take the saved setting

**Files:**
- Modify: `services/cowork_agent/storm/review/policy.py:262-274` (`_coordinator`): the `secret` branch returns `Verdict("deny", tier, found.reasons, message=DELEGATE)`. Add the module constant `DELEGATE = "A coordinator only reads. Hand this to a thread to do."`.
- Modify: `services/cowork_agent/storm/presets/common.py`:
  - `:61-73` (`PresetContext`): add `permissions: str | None = None` (the saved setting, API values).
  - `:95-103`: replace `thread_mode(features)` with `thread_mode(setting: str | None) -> PermissionMode` plus `SETTING_TO_MODE` and `DEFAULT_SETTING = "auto"`.
- Modify: `services/cowork_agent/storm/presets/thread.py:56`: `thread_mode(ctx.permissions)`; a try stays `deny_unasked`.
- Modify: `services/cowork_agent/storm/presets/plain_chat.py:32-37`: stop refusing `bypass`; refuse only modes not in the runtime's `permissions.mode` values.
- Test: `tests/test_storm_policy.py`, `tests/test_storm_policy_corpus.py`, `tests/test_storm_presets.py`.

**Interfaces:**
- Produces: `PresetContext.permissions`, `SETTING_TO_MODE`, `DEFAULT_SETTING`, `thread_mode(setting)`.

- [ ] Step 1: Write the tests:
  - `test_coordinator_secret_read_denied_not_asked`: from a coordinator, `ls *.md` and `cat ~/.ssh/config` both give `effect == "deny"` and `message == DELEGATE`.
  - `test_thread_mode_from_setting`: `None→"auto"`, `"auto"→"auto"`, `"auto_xo"→"auto_reviewed"`, `"skip"→"bypass"`.
  - `test_coordinator_ignores_project_mode`: a project-coordinator preset built with `permissions="skip"` has mode `deny_unasked`.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement. In `test_storm_policy_corpus.py`, change only the coordinator cases whose expected effect was `ask` to `deny`.
- [ ] Step 4: Run the three files. Expected: PASS.
- [ ] Step 5: Commit `storm: coordinators deny instead of asking; threads take the saved setting`.

### Task 5: Claude and Codex adapters: native modes at launch, confirmed

**Files:**
- Claude (`services/cowork_agent/adapters/claude_code/runtime/`):
  - `command.py`: `:25-32` add `"auto_reviewed": "auto"` to `MODES`; `:42` add `"auto_reviewed"` to `COORDINATOR_REFUSED`.
  - `support.py:36`: add `"auto_reviewed"` to the `MODES` tuple (the engine's `_validate` refuses any mode not listed there).
  - `__init__.py:190`: compute the credential rules only when `spec.permissions.mode in REVIEWED_BY_HOST`, else `()`.
  - `session.py`:
    - `:204-213`: a `current_permission_mode` that differs from `command.permission_mode(spec)` raises `RuntimeFailure("spec_refused", f"claude started in {actual}, the spec asked for {expected}")` instead of a notice.
    - `:650-670` (`update`): delete the `permission_mode` parameter and branch.
  - `support.py:160-170,196-198,220`: describe the three modes; delete the `update.permission_mode` feature.
- Codex (`services/cowork_agent/adapters/codex/runtime/`):
  - `params.py`:
    - `:21` add `"auto_reviewed"` to `MODES`; `:23` add it to `COORDINATOR_REFUSED`.
    - Replace `approval_policy(mode)` (`:71-79`) with `thread_permissions(mode) -> dict` (`approvalPolicy`, `sandbox`, `approvalsReviewer`, per the table) and `turn_permissions(mode) -> dict` (`approvalPolicy`, `sandboxPolicy`, `approvalsReviewer`).
    - Use them in `thread_params` (`:139`), `resume_params` and `turn_params` (`:173`).
    - Delete the module constant `SANDBOX` if nothing else uses it.
  - `session.py`:
    - After `thread/start`/`thread/resume`, compare the reply's `approvalPolicy`, `approvalsReviewer` and `sandbox.type` with `thread_permissions(mode)`. On a difference, raise `RuntimeFailure("spec_refused", …)`. Both replies carry these fields (seen live 12-04: the `thread/resume` reply echoed `approvalPolicy "never"` and `sandbox {"type":"dangerFullAccess"}`, and kept the old `approvalsReviewer` because it wasn't sent).
    - `:859-885` (`update`): delete the `permission_mode` branch.
  - `support.py:140-158,185-188,210`: `_permission_mode` uses the new `thread_permissions(mode)` (it calls `approval_policy` today); `auto`, `auto_reviewed` and `bypass` report `support="native"`, `enforced_by="cli"`. `permissions.auto` becomes `native` ("auto_review on workspace-write"); delete `update.permission_mode`.
- Test: `tests/test_claude_runtime.py`, `tests/test_codex_runtime.py`, `tests/test_codex_protocol.py`.

- [ ] Step 1: Write the tests:
  - `test_claude_mode_argv`: `auto` and `auto_reviewed` give `--permission-mode auto`; `bypass` gives `bypassPermissions`.
  - `test_claude_credential_rules_only_when_reviewed`: the settings file has `permissions.ask` in `auto_reviewed` and none in `auto` or `bypass`.
  - `test_claude_mode_mismatch_refuses`: the fake CLI's initialize reply has `current_permission_mode: "default"` while the spec asks `auto`, so `open()` raises `spec_refused`.
  - `test_codex_permissions_per_mode`: the exact dicts from the table for `auto`, `auto_reviewed`, `bypass` and `ask`.
  - `test_codex_mode_mismatch_refuses`: the fake `thread/start` reply has `approvalPolicy: "never"` for an `auto` spec, so `spec_refused`.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run the three files plus `venv/bin/python scripts/check_route_parity.py`. Expected: PASS.
- [ ] Step 5: Commit `claude, codex: native Auto and Skip at launch, confirmed against the CLI`.

### Task 6: Shared ACP and Grok: native modes at launch

**Files:**
- `services/cowork_agent/acp/session.py`:
  - `:221-233` (`tool_hook`): if `self.spec.permissions.mode not in REVIEWED_BY_HOST`, return `True` without calling the host. Grok's own mode then decides: its docs say a hook's allow "only declines to deny".
  - `:442-443` (`update`): unchanged; it still refuses live updates.
- `services/cowork_agent/acp/runtime.py`:
  - `:28`: `modes = ("ask", "accept_edits", "deny_unasked", "auto", "auto_reviewed", "bypass")`.
  - `:116-129`: `permissions.auto` becomes `native`; drop `update.permission_mode` from the list.
  - `:144-147` (`check`): a coordinator needs `deny_unasked`; any other session needs a mode in `modes`. Report `enforced_by="cli"` for `auto` and `bypass`, `"hook"` otherwise.
- `services/cowork_agent/adapters/grok_build/runtime/__init__.py:55-59` (`session_meta`): `autoMode = mode in ("auto", "auto_reviewed")`, `yoloMode = mode == "bypass"`. Sent on `session/new` and `session/load` alike: it's built for every start, so keep it outside the `not spec.resume` branch. Grok echoes no mode, so the report notes "accepted by grok; not echoed".
- Test: `tests/test_acp_session.py`, `tests/test_acp_runtimes.py`.

- [ ] Step 1: Write the tests:
  - `test_acp_hook_defers_in_auto_and_bypass`: the host's `decide_permission` isn't called.
  - `test_acp_hook_reviews_in_auto_reviewed`.
  - `test_grok_meta_per_mode`: the three `_meta` dicts.
  - `test_grok_meta_sent_on_resume`: a resumed spec in `bypass` sends `session/load` with `_meta.yoloMode is True`.
  - `test_acp_check_refuses_auto_for_coordinator`.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run the two files. Expected: PASS.
- [ ] Step 5: Commit `acp, grok: native Auto and Skip at launch`.

### Task 7: Antigravity adapter: native modes at launch, confirmed

**Files:** (`services/cowork_agent/adapters/antigravity/runtime/`)
- `session.py`: the hook. Both transports use it; `acp_session.AcpSession` subclasses it.
  - Move `DEFER = {"decision": "ask"}` here from `acp_session.py:97` (`acp_session` imports it).
  - Add `def _native_answer(self) -> dict[str, Any] | None`:
    - `None` for a coordinator, or for a mode in `REVIEWED_BY_HOST`;
    - `dict(DEFER)` for `auto`;
    - `{"decision": "auto_approve"}` for `bypass`.
  - `_pre_tool` (`:813-866`): right after the `if call.kind == "mcp": return await self._mcp_call(...)` line, return `_native_answer()` when it isn't `None`. Everything above that line stays as it is: internal tools, the refusal of agy's own permission tool and of custom sub-agent types, the spec's tool denies, question relay, MCP routing. Below it, XO's checks (protected paths, `~/.gemini/**`, own files, plan, accept-edits) run only in reviewed modes.
  - `:862-863`: `if self._mode in ("auto", "bypass"): return self._trusted_answer()` becomes `if self._mode == "auto_reviewed": return dict(DEFER)`. XO's checks have passed, and agy's Auto decides the rest.
  - Delete `_trusted_answer` (`:874-876`).
  - `_mcp_call` (`:908-917`): keep the sub-agent comms deny and `auto_approve` servers. Before the final `_ask`, return `_native_answer()` when it isn't `None`.
  - `:1170-1200` (`update`): delete the `permission_mode` branch.
- `acp_session.py`:
  - `_agy_auto` (`:404-405`) becomes `self._mode in ("auto", "auto_reviewed") and not self._coordinator`. `_wanted_mode` (`:619-622`) then gives `auto` for both, `plan` for `plan`, and `default` otherwise, including `bypass`, where the launch flag skips.
  - Delete `_trusted_answer` (`:407-409`).
  - Delete the sandbox workaround:
    - `SANDBOX_NOTE`, `sandbox_can_start` and `SandboxState` (`:98-150`);
    - the `sandbox=` parameter and `self._sandbox` (`:155-160`);
    - the `agy_sandbox_unavailable` notice (`:345-361`);
    - their mentions in the module docstring (`:25-31`) and in `__all__` (`:703`).
  - After `_sync_settings` (`:624+`), compare `self._agy["mode"]` with `_wanted_mode()`. `currentModeId` is kept at `:268` and `:351`. On a difference, raise `RuntimeFailure("spec_refused", f"agy is in {actual}, the spec asked for {wanted}")`.
  - `:651-680` (`update`): delete the `permission_mode` branch.
- `core.py:27,129,149,160,295-296`: drop `SandboxState` and every `self._sandbox` use; `AcpSession(...)` is built without `sandbox=`.
- `config.py`: delete `terminal_sandbox()` and `SANDBOX`, and remove both from `__all__` and from the docstring. A saved `terminal_sandbox` value is then ignored, like any unknown key.
- `argv.py`:
  - `:26`: add `"auto_reviewed"` to `MODES`. `:28`: add it to `COORDINATOR_REFUSED`.
  - `:31-45` (print): `auto` and `auto_reviewed` add `--mode auto`; `bypass` adds `--dangerously-skip-permissions`.
  - ACP launch argv (`:47+`): add `--dangerously-skip-permissions` for `bypass`.
- `support.py:135-153,182-186,210,232,245`: `_permission_mode` reports `auto`, `auto_reviewed` and `bypass` as `support="native"`, `enforced_by="cli"`. Delete the "trusted auto … sandbox" note. `permissions.auto` becomes `native`; delete `update.permission_mode`.
- Tests:
  - Delete the sandbox-fallback tests in `tests/test_agy_acp.py` and `tests/test_runtime_conformance.py` (`grep -n "SandboxState\|sandbox_can_start\|terminal_sandbox\|agy_sandbox_unavailable"`). Delete only those; list their names in the commit message.
  - Add to `tests/test_agy_acp.py`, `tests/test_agy_runtime.py` and `tests/test_agy_plugin.py`.

- [ ] Step 1: Write the tests:
  - `test_agy_acp_auto_sets_native_auto`: `auto` and `auto_reviewed` send `session/set_mode` `auto`; `bypass` sends `default`.
  - `test_agy_bypass_launch_flag`: the ACP and print argv both contain `--dangerously-skip-permissions` only in `bypass`.
  - `test_agy_hook_native_in_auto_and_bypass`: a write to `~/.gemini/settings.json` gets `{"decision":"ask"}` in `auto` and `{"decision":"auto_approve"}` in `bypass`. In both, the host isn't called.
  - `test_agy_mcp_call_native_in_auto`: a non-XO MCP tool in `auto` gets `{"decision":"ask"}`, and the host isn't called.
  - `test_agy_hook_still_relays_in_auto`: a question tool in `auto` still reaches the host's `answer_question`.
  - `test_agy_hook_reviews_in_auto_reviewed`: the same `~/.gemini/settings.json` write is refused by XO. A plain write in the project gets `{"decision":"ask"}`.
  - `test_agy_mode_mismatch_refuses`: `currentModeId: "default"` after `set_mode auto` gives `spec_refused`.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run `tests/test_agy_acp.py tests/test_agy_runtime.py tests/test_agy_plugin.py tests/test_agy_protocol.py tests/test_agy_wire.py tests/test_runtime_conformance.py`. Expected: PASS.
- [ ] Step 5: Commit `agy: native Auto and Skip at launch, confirmed against the CLI; drop the sandbox workaround`.

### Task 8: Saved setting, API, and applying it to every thread

**Files:**
- Store:
  - `services/cowork_agent/storm/store/schema.sql:187-197`: append `permissions TEXT CHECK (permissions IS NULL OR permissions IN ('auto', 'auto_xo', 'skip'))` as the last column of `intelligence`.
  - `services/cowork_agent/storm/store/migrations.py`: add `STEPS[10]`, `ALTER TABLE intelligence ADD COLUMN permissions TEXT CHECK (…)`, with exactly the schema's text, so `verify=_difference` passes.
  - `services/cowork_agent/storm/store/db.py:37`: `SCHEMA_VERSION = 10`.
  - Additive and nullable: existing rows read `NULL`, meaning "follow the project" for a thread and `auto` for a chat.
- `services/cowork_agent/storm/chats/views.py`:
  - `_pin` (`:30-33`): also read `permissions`. `_set_pin` (`:36-45`) takes it as one more field; `set_by`/`set_at` record who set it and when.
  - Before adding the thread-scope row, grep for code that treats the existence of a thread `intelligence` row as a model pin (`grep -rn "FROM intelligence" services`). A row holding only `permissions` must read as "no model, effort or agent pin" everywhere.
  - `update_chat` (`:66-92`) and `update_thread` (`:205-240`): take `permission_mode`. `None` clears the value. Write it, then call `_apply_permissions` after the write commits.
  - Add `async def _apply_permissions(chats: Chats, chat: Mapping[str, Any], thread_ts: str | None) -> list[str]`:
    - Targets: for a chat change (`thread_ts is None`), every thread of the chat whose session isn't retired and that has no override of its own; for a thread change, that thread's session. Read the targets from the store, not from the engine's live sessions: `engine.update` works on live and cold sessions alike, and a cold one starts in the new mode.
    - Coordinators are never targets.
    - Each target gets `chats.engine.update(sid, permission_mode=SETTING_TO_MODE[effective])`.
    - One target failing doesn't stop the rest. It logs `log.warning("storm: thread %s kept %s: %s", ts, old, exc.message)` and posts a system message in that thread: "Couldn't switch this thread to {label}: {exc.message}". It returns the thread ts values that failed.
    - Log one line per change: `log.info("storm: chat %s permission mode %s -> %s (%d threads)", …)`. Never log anything else.
- `services/cowork_agent/storm/chats/__init__.py`:
  - `start_thread` (`:521`): add the keyword `permissions: str | None = None`, the thread's own override (a continuation passes it).
  - Inside `create(w, …)`, when it's set, upsert the thread's `intelligence` row with it.
  - The effective setting is `permissions`, else the chat's saved value, else `DEFAULT_SETTING`. It goes into `PresetContext(permissions=…)` at `:553`.
  - **Race fix.** A mode change can land between this read and the session's creation. After `create` commits, read the effective setting again. If it differs from the one the session was built with, call `self.engine.update(session_id, permission_mode=SETTING_TO_MODE[now])` before the first turn. Together with `_apply_permissions` reading its targets from the store after its own write, every order of "change the mode" and "start a thread" ends in the saved mode.
  - Job runs start threads through this same function, so they need no other change.
- `services/cowork_agent/storm/chats/continuation.py:134-168` (`_continue`): read the old thread's own `permissions` and pass it to `start_thread(…, permissions=…)`. A continued thread keeps its override, as it keeps its persona.
- `routers/cowork_agent/storm/chats.py`:
  - `ChatUpdate` (`:31-35`) and `ThreadUpdate` (`:57-62`): `permission_mode: Optional[Literal["auto", "auto_xo", "skip"]] = None`. Tell "not sent" apart from "sent as null" the way the existing nullable fields of these models do. Null clears. Any other value is a 422 from the model.
  - The views behind `GET /api/chat/chats/{id}` and `GET …/threads/{ts}` add the one key below. Same auth as the existing fields; no new route.
- Test: `tests/test_storm_chats.py`, the existing migration test (`grep -ln "SCHEMA_VERSION\|migrate(" tests`), `tests/test_storm_continuation.py`, `tests/test_storm_jobs.py`.

**Interfaces:**
- Consumes: `SETTING_TO_MODE`, `DEFAULT_SETTING`, `PresetContext.permissions` (Task 4); `Engine.update(sid, permission_mode=…)` (Task 2).
- Produces exactly one new key, `permission_mode`, with the same meaning on read and write:
  - `GET /api/chat/chats/{id}`: the project's setting, `"auto"` when unset.
  - `GET …/threads/{ts}`: the thread's own setting, or null when it follows the project. No other permission key is added.
- Produces `start_thread(…, permissions: str | None = None)`.

- [ ] Step 1: Write the tests:
  - `test_patch_chat_permission_mode_roundtrip`: set `skip`, read it back, then null reads `auto`. A thread set to `auto_xo` reads `auto_xo`, and after null reads null.
  - `test_patch_rejects_unknown_mode`: `"bypass"` and `"yolo"` give 422, and nothing is saved.
  - `test_chat_mode_change_reaches_live_threads_without_override`: thread A has no override, and its session's spec mode becomes `bypass`. Thread B is overridden to `auto_xo` and stays `auto_reviewed`.
  - `test_chat_mode_change_reaches_cold_threads`: an idle thread with no process gets the new mode in its saved spec.
  - `test_apply_failure_is_reported_and_others_continue`: one target's `engine.update` raises `SessionRefused`. The other threads still switch; the failed one gets the system message.
  - `test_mode_change_racing_thread_start`: patch the chat to `skip` after `start_thread` has read the old setting and before `create`. The new session's saved mode is `bypass`.
  - `test_new_thread_and_job_take_project_mode`.
  - `test_continuation_keeps_thread_override`: the old thread is overridden to `auto_xo`. The new thread's `permission_mode` reads `auto_xo` and its session mode is `auto_reviewed`.
  - `test_permissions_row_is_not_a_model_pin`: a thread row holding only `permissions` leaves model routing as it was.
  - `test_coordinator_untouched_by_chat_mode`.
  - `test_migration_9_to_10_adds_permissions`: a v9 store with rows migrates. Old rows read `NULL`, and the CHECK refuses `'bypass'`.
- [ ] Step 2: Run them. Expected: FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run the test files above plus `venv/bin/python scripts/check_route_parity.py`. Expected: PASS.
- [ ] Step 5: Commit `storm: save the permission mode per project and thread; apply it to every thread`.

### Task 9: Live verification through XO (no code)

- [ ] On this machine, with XO restarted on the branch, for each of Claude, Codex, Grok and Antigravity:
  - **Project set to Auto:** start a thread that runs routine commands, then writes `.git/hooks/pre-commit`. Routine work opens no review item. Where the CLI escalates (Grok did on 12-04), the item has only allow/deny.
  - **Switch to Skip mid-turn:** that turn finishes unchanged; the next turn runs the same write unasked; `native_id` is unchanged. Then switch back to Auto.
  - **Project set to Auto + XO:** a write to `.xo/` is denied by XO, as today.
- [ ] In the project chat, ask the coordinator to run `ls *.md` and to read `~/.ssh/config`. No review item opens, and the coordinator answers with the delegate message.
- [ ] Upgrade: start the branch on a copy of this machine's real v9 store (`cp`, never the original). It migrates to v10, and every existing project reads `auto`.
- [ ] Record the results in the PR description, with the upgrade note and the rollback note from "Production readiness".
