#!/usr/bin/env bash
# Update the installed xo-space and xo-coworker to the head of a branch, then
# restart both the way the workspace's startup script does. Started by
# services/coworker/updates (Settings > Updates) in its own session, so it
# outlives the backend it restarts; it can also be run by hand:
#
#   runner.sh <run-dir> <space-branch> <coworker-branch> [reinstall]
#
# Runs are one at a time: the lock is <run-dir>/../lock. A second runner exits
# 3 at once and leaves no run folder behind.
#
# No rollback by design: /opt is rebuilt from the image at every space restart,
# so a restart puts the shipped version back. A failure before the copy step
# changes nothing; a failure after it says so and points at the restart.
# Progress goes to <run-dir>/state.json, the details to <run-dir>/log.
#
# Nothing is recorded about what an install runs: an install is updated when
# its files differ from the branch head's, and checked against them after the
# copy (files the branch doesn't track, like venv/ or dist/, don't count). The
# frontend is also updated when its published or served build isn't the head's.
# With "reinstall" both are installed again even where nothing differs.
set -uo pipefail
RUN=$1 SPACE_BRANCH=$2 COWORK_BRANCH=$3 REINSTALL=${4:-}
SPACE=${XO_UPDATE_SPACE_DIR:-/opt/xo-space}
COWORK=${XO_UPDATE_COWORK_DIR:-/opt/xo-cowork/frontend}
SPACE_PORT=${XO_UPDATE_SPACE_PORT:-5002} COWORK_PORT=${XO_UPDATE_COWORK_PORT:-3000}
SPACE_REPO=${XO_UPDATE_SPACE_REPO:-https://github.com/quirq-ai/xo-space.git}
COWORK_REPO=${XO_UPDATE_COWORK_REPO:-https://github.com/sharmasuraj0123/xo-coworker.git}
LOGS=${XO_UPDATE_LOG_DIR:-/tmp}        # where the startup script keeps xo-space.log/.pid etc.
STAGE=$RUN/stage
umask 022

# One update at a time. The lock is held on fd 9 and never passed to a server.
mkdir -p "$(dirname "$RUN")" && exec 9>>"$(dirname "$RUN")/lock" || exit 3
flock -n 9 || { echo "another update is already running" >&2; exit 3; }
mkdir -p "$RUN" && exec >>"$RUN/log" 2>&1 </dev/null

state() {   # state <phase> <message>
    jq -n --arg p "$1" --arg m "$2" --arg t "$(date -u +%FT%TZ)" '{phase:$p, message:$m, at:$t}' \
        > "$RUN/state.tmp" && mv "$RUN/state.tmp" "$RUN/state.json"
    echo "$(date -u +%T) [$1] $2"
}
finish() { rm -rf "$STAGE"; state "$1" "$2"; exit "$3"; }
before() { finish failed "$1; nothing was changed" 1; }
after()  { finish failed "$1. Restart the space to go back to the installed version" 2; }

git_() {   # no user/system config, hooks or fsmonitor; https only
    env GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https \
        git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"
}
differs() {   # differs <clone> <install>: the install doesn't hold exactly the files of the clone's HEAD
    local index; index=$(mktemp "$STAGE/index.XXXXXX") && rm -f "$index" || return 0
    GIT_INDEX_FILE=$index git_ --git-dir="$1/.git" --work-tree="$2" read-tree HEAD || return 0
    GIT_INDEX_FILE=$index git_ --git-dir="$1/.git" --work-tree="$2" update-index -q --refresh
    ! GIT_INDEX_FILE=$index git_ --git-dir="$1/.git" --work-tree="$2" diff-files --quiet
}
listener() { ss -Hltnp "sport = :$1" | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2; }
stop() {   # stop the server on port $1, and the agent sessions it started (never this runner)
    local pid kids; pid=$(listener "$1"); [ -n "$pid" ] || return 0
    kids=$(pgrep -P "$pid" | grep -vx "$$")
    kill "$pid"
    for _ in $(seq 30); do [ -z "$(listener "$1")" ] && break; sleep 1; done
    [ -n "$(listener "$1")" ] && { kill -9 "$pid"; sleep 2; }
    [ -n "$kids" ] && kill $kids 2>/dev/null
    [ -z "$(listener "$1")" ]
}
serving() {   # the build the frontend on $COWORK_PORT serves now; empty when it is down or unbuilt
    curl -fsSI --max-time 3 "http://127.0.0.1:$COWORK_PORT/" 2>/dev/null | tr -d '\r' |
        awk -F': ' 'tolower($1)=="x-xo-ui-version"{print $2}'
}
up() {   # up <port> <seconds> <curl args...>: the server on <port> answers
    local port=$1 n=$2; shift 2
    for _ in $(seq "$n"); do curl -fsS -o /dev/null --max-time 3 "$@" && [ -n "$(listener "$port")" ] && return 0; sleep 1; done
    return 1
}

# --- prepare: nothing live is touched until both are fetched and built -------
state prepare "Downloading $SPACE_BRANCH and $COWORK_BRANCH"
rm -rf "$STAGE"; mkdir -p "$STAGE"
git_ clone -q --depth 1 --branch "$SPACE_BRANCH" "$SPACE_REPO" "$STAGE/space" ||
    before "could not download xo-space $SPACE_BRANCH (is the internet reachable, and does the branch exist?)"
git_ clone -q --depth 1 --branch "$COWORK_BRANCH" "$COWORK_REPO" "$STAGE/cowork" ||
    before "could not download xo-coworker $COWORK_BRANCH (is the internet reachable, and does the branch exist?)"
SPACE_COMMIT=$(git_ -C "$STAGE/space" rev-parse HEAD) COWORK_COMMIT=$(git_ -C "$STAGE/cowork" rev-parse HEAD)
DO_SPACE=0 DO_COWORK=0
differs "$STAGE/space" "$SPACE" && DO_SPACE=1
# The frontend is always built: an install whose files match can still lack the
# build (an update that stopped after copying), or serve an older one.
state prepare "Building the frontend"
( cd "$STAGE/cowork" && npm ci --no-audit --no-fund && npm run build ) || before "the frontend build failed"
NEW_BUILD=$(head -1 "$STAGE/cowork/dist/current")
{ differs "$STAGE/cowork" "$COWORK" || [ "$(head -1 "$COWORK/dist/current" 2>/dev/null)" != "$NEW_BUILD" ] ||
  [ "$(serving)" != "$NEW_BUILD" ]; } && DO_COWORK=1
[ "$REINSTALL" = reinstall ] && DO_SPACE=1 DO_COWORK=1
[ $DO_SPACE$DO_COWORK = 00 ] && finish ok "Already up to date" 0

# The install's dist/ must take the new build: it may be missing (the frontend
# then serves its sources), not ours to write, or hold a stopped run's leftovers.
if [ $DO_COWORK = 1 ]; then
    mkdir -p "$COWORK/dist" && [ -w "$COWORK/dist" ] ||
        before "$COWORK/dist can't be written by $(id -un) ($(ls -ld "$COWORK/dist" 2>&1))"
    rm -rf "$COWORK/dist"/.new-* || before "could not remove an earlier update's leftovers in $COWORK/dist"
    if [ -e "$COWORK/dist/$NEW_BUILD" ] && [ ! -f "$COWORK/dist/$NEW_BUILD/.build.json" ]; then
        rm -rf "$COWORK/dist/$NEW_BUILD" || before "could not remove the incomplete build $COWORK/dist/$NEW_BUILD"
    fi
fi

# --- backend -------------------------------------------------------------------
if [ $DO_SPACE = 1 ]; then
    state backend "Updating the backend to ${SPACE_COMMIT:0:8}"
    rsync -a --delete --exclude=/.git --exclude=/venv --exclude=/.env \
          --filter='-p __pycache__/' --filter='-p *.pyc' "$STAGE/space/" "$SPACE/" || after "copying the backend failed"
    differs "$STAGE/space" "$SPACE" && after "the backend's files don't match ${SPACE_COMMIT:0:8} after copying"
    "$SPACE/venv/bin/python" -m pip install -q -r "$SPACE/requirements.txt" ||
        after "installing the backend's packages failed (is the internet reachable?)"
    stop "$SPACE_PORT" || after "the old backend did not stop"
    ( cd ~ && PORT=$SPACE_PORT exec setsid nohup "$SPACE/venv/bin/python" "$SPACE/server.py" \
        >>"$LOGS/xo-space.log" 2>&1 9>&- ) &
    up "$SPACE_PORT" 120 "http://127.0.0.1:$SPACE_PORT/health" ||
        { tail -20 "$LOGS/xo-space.log"; after "the new backend did not start (its log is $LOGS/xo-space.log)"; }
    listener "$SPACE_PORT" > "$LOGS/xo-space.pid"
fi

# --- frontend ------------------------------------------------------------------
if [ $DO_COWORK = 1 ]; then
    state frontend "Updating the frontend to ${COWORK_COMMIT:0:8}"
    rsync -a --delete --exclude=/.git --exclude=/dist --exclude=/node_modules \
          --filter='-p __pycache__/' "$STAGE/cowork/" "$COWORK/" || after "copying the frontend failed"
    # publish.py keeps a build that is already there, so a reinstall refreshes it first.
    # A build is named by its contents' hash: each file is replaced in one step by the
    # same build's, so stopping part way leaves a whole build, never a missing one.
    if [ "$REINSTALL" = reinstall ] && [ -e "$COWORK/dist/$NEW_BUILD" ]; then
        rsync -a --checksum --delete-after "$STAGE/cowork/dist/$NEW_BUILD/" "$COWORK/dist/$NEW_BUILD/" ||
            after "replacing the frontend build failed"
    fi
    out=$({ cp -a "$STAGE/cowork/dist/$NEW_BUILD" "$COWORK/dist/.new-$NEW_BUILD" &&
            python3 -I "$COWORK/tools/build/publish.py" "$COWORK/dist/.new-$NEW_BUILD" "$NEW_BUILD"; } 2>&1) ||
        { echo "$out"; rm -rf "$COWORK/dist/.new-$NEW_BUILD"; after "publishing the new frontend build failed: $(tail -1 <<<"$out")"; }
    echo "$out"
    rm -rf "$COWORK/dist/.new-$NEW_BUILD"
    differs "$STAGE/cowork" "$COWORK" && after "the frontend's files don't match ${COWORK_COMMIT:0:8} after copying"
    stop "$COWORK_PORT" || after "the old frontend did not stop"
    ( cd "$COWORK" && HOST=127.0.0.1 PORT=$COWORK_PORT XO_API=http://127.0.0.1:$SPACE_PORT \
        exec setsid nohup /usr/bin/python3 serve.py >>"$LOGS/xo-cowork-frontend.log" 2>&1 9>&- ) &
    up "$COWORK_PORT" 30 "http://127.0.0.1:$COWORK_PORT/" ||
        { tail -20 "$LOGS/xo-cowork-frontend.log"; after "the new frontend did not start"; }
    [ "$(serving)" = "$NEW_BUILD" ] ||
        after "the frontend is not serving the new build $NEW_BUILD"
    listener "$COWORK_PORT" > "$LOGS/xo-cowork-frontend.pid"
fi
finish ok "Updated" 0
