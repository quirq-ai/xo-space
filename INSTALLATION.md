# Install and run Quirq

## From Codex

Add the marketplace with `codex plugin marketplace add quirq-ai/xo-space`, then
open **Plugins → Quirq → XO Space** and click **Install**. In a new Codex task,
say **“Open XO Space”** or **“Install XO Space in ~/work.”** The plugin handles
first setup and opens the local UI; fresh installs use the Codex backend.

The default workspace is `~/xo-workspace`, separate from Codex's plugin cache.
Keep the server's task/terminal running; ask Codex to open Space to start it again.
Existing installs retain their backend and configuration. A working authenticated
Codex CLI is required for agent chat (`CODEX_CLI_PATH` supports a bundled CLI).
See the [Codex plugin guide](plugins/quirq/README.md) for supported environments,
branch selection, updates, removal and troubleshooting.

## From a terminal

Pick a directory to keep Quirq in, then run:

```bash
curl -fsSL https://quirq.ai/install | sh
```

Open <http://localhost:5002/space/>.

The command:

1. installs [uv](https://docs.astral.sh/uv/) if it is missing;
2. clones Quirq into `./xo-space`, named after the repository;
3. creates `./xo-space/venv` with Python 3.12, downloading an interpreter if
   the host has none, and installs `requirements.txt`;
4. creates `./.quirq`, and treats the current directory as your projects root;
5. reports which optional tools are present; and
6. starts the server in the foreground and prints the URL.

Press Ctrl-C to stop it. Run the same command again to update and restart.

## Your first run

What you see first depends on where you ran the installer. Quirq does not
create anything for you: it watches the directory you installed in — your
workspace, the *XO root* — and shows what is there.

- **An empty directory:** the Projects List says **No projects yet**,
  and Overview, Graph, Tree and Timeline draw the same empty map. Setup and
  the offline Wiki overview work fully; Sessions shows *no data* until a
  runtime has run a session on this machine.
- **A directory that already holds folders:** every non-hidden folder is
  listed as a project on the spot — your existing repos, scratch folders, and
  the `xo-space` checkout the installer just made — each marked
  *unscaffolded*. Big repos count toward the map's file cap (400 per project,
  1,500 across the workspace), so a very full directory shows a trimmed
  picture. If that is not the collection you meant, point the XO root at a
  narrower directory from the Setup tab; it changes which folders are listed
  and never moves files.

Open **Wiki** at the top right for the local overview. It links to the
[full Space guides](https://docs.quirq.dev/docs/space), which open online in a new tab.

**A project is a direct child folder of the workspace.** The folder name is
the project id, and the watcher lists every non-hidden folder it finds on its
next tick. A plain folder shows up as *unscaffolded* (browsable, no `.xo/`
metadata yet); a project created through the API is *scaffolded* — it gets
`.xo/project.json` and one short `AGENTS.md` that tells any agent working there
the folder's rules (every agent CLI loads it on its own).

Two ways to get a project in:

1. **Drop a folder in** — `git clone <repo> <workspace>/my-app`, `mkdir`, or
   copy. It appears unscaffolded within a tick.
2. **Call the API yourself:**

   ```bash
   curl -X POST http://localhost:5002/api/files/mkdir \
     -H 'Content-Type: application/json' \
     -d '{"path": "<XO root>/my-app", "scaffold": true, "display_name": "My App"}'
   ```

   The path must be a direct child of the XO root (400 otherwise, 409 if the
   folder exists). The root is printed by the installer (`XO projects:`),
   shown in the Setup tab, and returned by `GET /api/config/workspace`.

Space opens on **Projects → Overview** (`#/projects/overview`). Projects
contains **Overview | Data | Timeline | Manage**, with **List | Graph | Tree**
inside Data. Sharing is under Inbox. `#/dashboard` still opens Overview.

Tabs fill in stages: any folder lights up Projects (Overview, List, Graph,
Tree); a scaffolded project adds identity and todos; a `.git` inside
the project adds a Timeline lane and file dates; an agent session adds live
badges, drawer events and Sessions telemetry; credentials (Setup or `.env`)
enable chat, connectors and backup. Nothing is required just to browse.

Before the first chat, check three things in Setup: the roots are the ones you
meant, the agent CLI is on the server's PATH (`claude` or `codex` — the
installer does not install it; `npm install -g @anthropic-ai/claude-code`),
and a credential is saved (Setup values are write-only and outrank `.env`).

## Stopping and starting again

Ctrl-C stops the server; nothing supervises it, so nothing restarts it. The
startup banner prints both ways back, from the directory you installed in:

```bash
./xo-space/install.sh                      # start again, no update
curl -fsSL https://quirq.ai/install | sh   # update to the latest main, then start
```

Running the one-liner from *inside* `./xo-space` is fine: the installer
notices it is standing in a checkout and uses that one, with the directory
above as the workspace, rather than cloning a second copy into it. It also
leaves a checkout alone when it has local changes, or when it is on a branch
other than the one it tracks (`main`, or `QUIRQ_SOURCE_REF`), so a
development clone is never silently reset.

The short URL serves a small POSIX-sh bootstrap that downloads `install.sh`
to a temporary file and runs it under `bash`, which is why `| sh` works. If
you fetch `install.sh` itself, pipe it to `bash`, not `sh` — the script uses
`BASH_SOURCE` and `set -o pipefail`, neither of which exists in POSIX `sh`.

## Uninstalling

`uninstall.sh` removes everything the installer created and keeps your
projects. Run it the way you run the installer — from the workspace:

```bash
./xo-space/uninstall.sh
```

It stops the running server first (the `cowork-api.sh` daemon included),
and then removes the managed checkout (venv, `.env`, and the
`rclone.conf` / `mcp-tokens.json` connector credentials with it), the
`.quirq` state root (all but `secrets/`, which keeps your credentials) — `roots.env` is read first, so a root moved from the
Setup tab is found — the workspace-tier `.xo/` the watcher wrote, the
derived telemetry DB in `~/.argus`, and a legacy `~/.xo-cowork` migration
source. It ends with a summary of exactly what was removed and what was
kept, and running it again when nothing is installed exits cleanly.

Three deliberate protections:

- **Your project folders under the XO root always stay.** `--purge-projects`
  (or `--all`) deletes them too, but only after you type the XO root path
  back at an interactive prompt — there is no non-interactive purge.
- **A checkout with local changes is kept** (its venv is still removed);
  `--force` overrides. An in-place install — you cloned the repo yourself
  and it doubles as the XO root — is never deleted wholesale: only what the
  installer created inside it is.
- `--dry-run` prints the full plan and removes nothing; `--yes` skips the
  confirmation for scripted use.

The installer adds no PATH entries, cron jobs, or launchd/systemd units, so
there are none to remove. uv (`~/.local/bin/uv`) is a general-purpose tool
the installer may have fetched; it is left in place.

## Prerequisites

`git` is required: Quirq uses it to download itself, and at runtime for project
sync and history.

Everything else is optional. The script prints a readiness table at startup
naming what each missing tool costs you:

| Tool | Used for |
|---|---|
| `node`, `npm` | installing the agent CLI |
| `gh` | xo-projects-sync backup repositories |
| `rclone` | Google Drive and OneDrive connectors |
| `gpg` | encrypted backup and restore |

Nothing here is fatal. A missing tool disables its feature and nothing else.

## The agent CLI

Quirq does not install anything beyond `requirements.txt`. It runs on your own
machine, so it will not `apt-get`, pipe an installer to your shell, or
`npm install -g` behind your back.

That means you install the agent CLI yourself, once:

```bash
npm install -g @anthropic-ai/claude-code
```

To opt back into the automatic bootstrap — apt packages, Node via nvm, and the
CLI — start with `QUIRQ_SKIP_BOOT_INSTALL=0`.

## Local data

Everything lives under the directory you launched from, so an install is
self-contained and you can move or delete it as one folder.

| Path | Purpose |
|---|---|
| `.` | Your projects root — each project is a subdirectory with its own `.xo` |
| `./xo-space` | The Quirq source checkout |
| `./xo-space/venv` | Python environment, made by uv — it has no `pip`. To add packages (e.g. the test suite): `~/.local/bin/uv pip install --python ./xo-space/venv/bin/python -r <file>`; uv itself lives in `~/.local/bin`, which the installer does not add to your shell's PATH |
| `./.quirq` | Runtime configuration, saved credentials, watcher activity, cursors, locks, and other machine-local state, including `logs/quirq.log` (server output) and `inbox/activity/commands.log` (every external command Quirq runs; at 5 MB it becomes `inbox/activity/archive/commands.<stamp>.log`, which nothing deletes for you; with `QUIRQ_COMMAND_LOG_ARCHIVE=false` it replaces `inbox/activity/commands.log.1` instead, so at most two files exist). If you move the Quirq state root from Setup, both logs move with it. |

Open the **Setup** tab after installation. It shows the paths in use, CLI
readiness, native session file counts, the active chat backend, and the watcher
source mode and tick interval. It also lets you configure a different XO
projects root and `.quirq` state root.

The Setup tab cannot restart the server for you — nothing supervises the
process. When it reports that a restart is required, press Ctrl-C and run the
command again.

## Running from a clone

If you already have a checkout, run the script from inside it:

```bash
git clone https://github.com/quirq-ai/xo-space
cd xo-space
./install.sh
```

It detects the checkout, uses that working tree in place, and never runs a git
command against it — your local edits are left alone. In this mode
the repository itself becomes the projects root and `./.quirq` is created
inside it. Both are already in `.gitignore`.

## Configuration

Every value is overridable from the environment:

| Variable | Default |
|---|---|
| `PORT` | `5002` |
| `HOST` | `127.0.0.1` |
| `XO_PROJECTS_ROOT` | installer: the launch directory. `server.py` without it falls back to `~` |
| `QUIRQ_STATE_ROOT` | `./.quirq` |
| `QUIRQ_APP_DIR` | `./xo-space` |
| `QUIRQ_SOURCE_REF` | `main` |
| `AGENT_NAME` | `claude_code` |
| `QUIRQ_SKIP_BOOT_INSTALL` | `1` |

For example:

```bash
curl -fsSL https://quirq.ai/install | PORT=8080 XO_PROJECTS_ROOT=/absolute/path sh
```

On first run the installer writes `./xo-space/.env` (the checkout's `.env`) recording exactly what it used,
then never rewrites it — it is yours to edit. Change a value there and re-run
`./install.sh` to apply it. Credentials are written commented out; uncomment
the ones you need, or configure them through the Setup tab instead.

Precedence, highest first:

1. variables exported in your shell — `PORT=8080 ./install.sh`
2. `./xo-space/.env`
3. the defaults above

The Setup tab's `runtime.env` and `secrets.env` are loaded with `override=True`
and beat all three, so the tab stays authoritative for whatever it manages.

Roots are also read from `settings/roots.env` in the state root, which the Setup tab
writes. Explicit environment variables take precedence over it.

Quirq refuses to start if the projects root and state root are nested inside
one another, or if the checkout sits inside the state root — relocating the
state root copies it wholesale, and it must not drag a checkout or your
projects along.

The one exception is the default layout: the state root may be a *hidden*
directory directly inside the projects root, as `./.quirq` is. Project
enumeration skips dot-prefixed entries, so it can never be mistaken for a
project. A visible `./quirq` state root, or one nested deeper, is still
rejected.

## Installer trust

The installer only runs from a checkout nobody else can change. It checks
the script's directory (and, when you run the one-liner from inside a
checkout, the launch directory) for owner, world-writable parents, and
ACLs, then **stops** rather than fall back to a managed clone over an
untrusted tree. It never `git reset`s an untrusted tree. A managed, clean
checkout on the tracked branch still fast-forwards with
`git reset --hard FETCH_HEAD`.

## Health checks

`GET /api/doctor` is the read-only health report for the state root
(Setup → Server → Technical details). Concurrent pages share one run; past
60 s a caller gets `503 doctor_timeout` while the run continues. The one
write is `POST /api/doctor/runtime-leftovers/{key}/move-aside`, which moves
orphaned runtime history aside. It is refused with `409 doctor_identity_lost`
when the folder is the earlier history of a project that still exists.

Once a day, `services/upkeep/` looks at log shape and starts a repair only
when it is needed. The repair packs and dedupes command and turn logs; it
deletes no content.

## OpenClaw gateway

`config/agents/openclaw/agent.sh` owns setup, start, stop and restart.

- **New config** is written with `openclaw config set --batch-json`, which
  validates and refuses retired keys. The old hand-written templates are
  gone (they set `channels.whatsapp.debounceMs`, which the gateway has
  rejected since 2026.10: exit 78, ten retries, then give up).
- **New installs** pin the CLI at 2026.12.2 (`OPENCLAW_VERSION` overrides;
  `latest` restores the unpinned install).
- **`agent.sh stop`** waits up to 90 s, then SIGKILL, so a busy gateway can
  close plugins. **`restart`** always uses 10 s to fit `/gateway/restart`'s
  30 s timeout. Start and restart refuse an invalid config; a gateway that
  exits 78 is not retried.
- Hermes is a separate gateway (`hermes gateway run` on `:8642`).

## Remote Control

API-only in this repo; Space UI has no button.

- **Claude Code:** `POST /api/remote-control/start` runs
  `claude remote-control` in `XO_RC_DIR` (default `~`). Native login only:
  `~/.claude/.credentials.json` is required; token env vars are stripped.
- **Codex:** the same routes start the app-server daemon. Pairing codes
  from `POST /api/remote-control/pair` are credentials (body, never the URL,
  never logged). `start`/`stop` may answer `pending` if they outlast 20 s;
  `GET /api/remote-control/status` follows.

## Antigravity CLI

`agy` installs through Google's own installer
(`curl -fsSL https://antigravity.google/cli/install.sh | bash`), which
writes `~/.local/bin/agy` and runs `agy install` for PATH setup. XO lists
models live (`agy --output-format json models`); there is no hard-coded
catalog. `agy` has no uninstall or logout subcommand.

## Skills from GitHub

`POST /api/skills/sources/preview` shallow-clones a github.com repository
(no hooks, no submodules, no LFS) and lists its `SKILL.md` files. Confirm
with `POST /api/skills/install` `{preview_id, skills, project?}`. Nothing
from the repo runs. A preview lasts 15 minutes and is capped at 50 MB.
Catalogued skills (`GET /api/skills/catalog`) install by name only; their
commands live in `config/skills/catalog.json` and are never echoed back.

## Windows

Not supported. The server's boot hooks are bash scripts, and while they fail
non-fatally, no equivalent installer exists. Use WSL.
Run the installer from your Linux home (for example `~/work`), not from
`/mnt/c`: Windows drives do not keep Linux permissions, so other users could
change the code there, and the installer stops rather than run it.
