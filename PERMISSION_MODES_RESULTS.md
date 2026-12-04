# Permission modes: build results (Tasks 1–9)

Branch `xo/thread-297f86`, on 435df8ea. Run on 2026-12-04. For the PR description.

## Upgrade note (first line of the PR)

Every existing project starts on **Auto**. XO's policy stops judging threads that ran under it before:
Claude threads ran Claude's Auto plus XO's policy, and Codex ran `never`. To get the old behaviour
back, set the project to **Auto + XO**.

## Rollback note

The store goes from v9 to v10 with one additive, nullable column (`intelligence.permissions`), in XO's
checked migration and in one transaction. An older build refuses a v10 store. This was checked: the
base build 4734e723 refused the migrated copy with "written by a newer XO Space (store schema 10; this
one knows 9)". So rolling back the code means restoring the store from before the upgrade.

## Commits

| Task | Commit | Note |
|---|---|---|
| 1 | 37ebad97 | as planned |
| 2 | b87fc228 | as planned; plus `engine.py:1505`: an idle session waiting to respawn doesn't send queued input to the old process |
| 3 | e448811e | as planned |
| — | caecd6a5 | not in the plan: `opened_mode` is set before `runtime.open()`, so a permission request during open sees the mode (a coordinator would otherwise skip XO's policy then) |
| 4 | a574ba5a | as planned |
| 5 | abdc11bc | as planned; Codex skips its own-skill auto-accept outside reviewed modes |
| 6 | 0c5ab28b | as planned |
| 7 | 71829d9d | **deviation, see "agy's mode check" below** |
| 8 | fc4eab2c | with the approved refinements (see below) |
| 7 fix | 0fde5c9f | agy's mode check, as the plan meant it (see below) |

## Task 8: as built

- `PATCH /api/chat/chats/{id}` and `PATCH …/threads/{ts}` take `permission_mode`, one of
  `auto | auto_xo | skip`. Null clears it. Any other value is a 422 and nothing is saved.
- `GET` returns `permission_mode`:
  - on a chat, the project's setting (`auto` when unset);
  - on a thread, the thread's own setting (`null` when it follows the project).
- The creation transaction checks the setting (`create(w, …)` in `start_thread`), before the wake is
  queued. If the setting changed after the spec was built, the transaction rolls back and the start is
  built again, up to 3 retries. After that it is refused with `ChatRefused("permissions_changed", 409)`.
  There is no post-commit re-read and no `engine.update`.
- `Chats.permissions_lock(chat_id)` is held across the PATCH write and `_apply_permissions`, which reads
  each target's saved setting from the store. `start_thread` doesn't take it.
- Targets are the chat's thread and job sessions that aren't retired. Coordinators and Try runs are never
  targets.
- A thread row that holds only its permission setting is no model, effort or agent pin (`pin: {}`).
  Clearing the setting removes a row that holds nothing else.
- Schema is v10 (the workspace-coordinator branch takes v11). The store fixture
  `tests/fixtures/quirq-state/engine/xo.db.sql` was brought to v10, as every schema change does.
- `_apply_permissions` takes one keyword beyond the plan's signature, `was`: the setting it replaced,
  for the one log line.

Tests: the plan's 11, plus `test_overlapping_permission_patches_last_write_wins` and
`test_a_start_whose_mode_keeps_changing_is_refused`. The overlap test fails when the lock is replaced by
a no-op lock, so it does test the lock.

The named files and the store tests (`test_storm_chats`, `_continuation`, `_jobs`, `_store`,
`_store_migrations`): 159 passed. Also run: `test_storm_replacement`, `_personas_runs`,
`_routing_setup`, `_tasks`, `_chats_flows`, `_permission_modes` and `_presets`; all passed.
`check_route_parity.py`: OK.

## Test baseline notes

- `test_an_effort_change_waits_for_the_live_sub_agent` **passes**, at base 4734e723 and at HEAD. The
  reported 1-vs-2 CLI failure didn't reproduce.
- One combined run of the 20 Task 1–7 test files gave 5 failures: the runtimes and models probe tests in
  `test_claude_runtime.py` and `test_storm_engine_routes.py`. They pass alone, and with just their two
  files together (107 passed). They pass at base too. They are order or load sensitive and not caused
  by this work.

## Task 9: what was verified

**Store upgrade, on a copy of this machine's real store.**
- The live store is in WAL mode and in use, so I copied it with SQLite's backup API, opened read-only,
  rather than a raw `cp`.
- It migrated v9 → v10, and a second open didn't migrate again.
- Row counts and existing pins are unchanged, and the structure matches the schema (`_structure_difference`
  is None).
- All 5 chats read `permission_mode: "auto"`, and all 21 threads read `null`.

**Each real CLI, opened in each mode through its storm adapter.** No turn was sent. Scratch folder
`/tmp/pm-task9/work`; the probe is `/tmp/pm-task9/scripts/probe.py`.

| Runtime | auto | auto_reviewed | bypass |
|---|---|---|---|
| Claude | opened; `current_permission_mode: auto` | opened; `auto` | opened; `bypassPermissions` |
| Codex | opened; reply `on-request`, `auto_review`, `workspaceWrite` | same | opened; `never`, `user`, `dangerFullAccess` |
| agy (ACP) | opened once agy reported `auto` (re-run after 0fde5c9f) | opened; agy reported `auto` | opened; agy reported `default`, plus `--dangerously-skip-permissions` |
| Grok | opened (mode not echoed) | opened | opened |

**Not verified here: the XO-level checks of Task 9.** These are:
- Auto runs routine work with no review item;
- a switch to Skip mid-turn, with `native_id` unchanged;
- Auto + XO denies a write to `.xo/`;
- the coordinator answers `ls *.md` and `~/.ssh/config` with the delegate message.

They need XO restarted on this branch. The brief rules out restarting the live server on 5002. A second
full XO on a copy of the state could fire the job timers and start real scheduled runs, so I didn't
boot one. These checks are left for the owner after a restart on the branch.

## agy's mode check (Task 7 deviation)

The plan says: after `_sync_settings`, compare `self._agy["mode"]` with `_wanted_mode()`, and raise
`spec_refused` on a difference. The commit does something else. It refuses only when `session/set_mode`
returns an error, and its `test_agy_mode_mismatch_refuses` tests a refused `set_mode`.

Live, agy acknowledges `set_mode`, but its `current_mode_update` arrives after `_sync_settings`
returns. So the plan's literal check would refuse every Auto session on the real CLI. The mode does
become `auto`.

Fixed in 0fde5c9f. After `set_mode` at open, the session waits up to `MODE_CONFIRM_S` (10 s) for agy's
own `current_mode_update`, and opens only if that names the wanted mode. Otherwise it raises
`spec_refused` ("agy is in default, the spec asked for auto"), and the handle is abandoned. Mid-session
switches (plan → default) aren't gated. The fake's `acp.set_mode(...)` step emits the update.
`test_agy_mode_mismatch_refuses` now tests a reported mismatch, and `test_agy_refused_set_mode_refuses`
keeps the old refused-`set_mode` case. The agy and conformance test files gave 119 passed; route parity
OK. Live, all three modes opened with the reported mode confirmed.

Measured on the real CLI (5 raw ACP runs, plus the adapter in all three modes): agy sends
`current_mode_update` 0–3 ms after `set_mode`'s reply, and the adapter's wait took 0.0 ms every time,
because the update was already in by the time the check ran. The 10 s limit is reached only when agy
never reports the wanted mode; then the session is refused instead of running in the wrong mode. `agy
acp` has no `--mode` flag (only plain `agy` does), so it can't be launched straight into Auto.

## Known limits

- **Codex** doesn't confirm the mode on `thread/fork` (the reply is checked on start and resume only).
- **Claude** passes when `initialize` omits `current_permission_mode`: only a reported, different mode is
  refused.
- **Grok** doesn't echo its mode; XO's report says "CLI accepted the mode without echoing it".
- **agy** in Skip runs in `default` with the launch flag; the reported mode can't confirm the flag.
