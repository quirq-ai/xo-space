#!/usr/bin/env bash
# Update the installed xo-space and xo-coworker to the head of a branch, then
# restart both the way the workspace's startup script does. Started by
# services/coworker/updates (Settings > Updates) in its own session, so it
# outlives the backend it restarts; it can also be run by hand:
#
#   runner.sh <run-dir> <space-branch> <coworker-branch>
#
# Runs are one at a time: the lock is <run-dir>/../lock. A second runner exits
# 3 at once and leaves no run folder behind.
#
# No rollback by design: /opt is rebuilt from the image at every space restart,
# so a restart puts the shipped version back. A failure before the copy step
# changes nothing; a failure after it says so and points at the restart.
# Progress goes to <run-dir>/state.json, the details to <run-dir>/log.
#
# What each install runs is recorded beside its files, in <install>/.xo-install
# (JSON: branch, commit, updated_at), the moment its files change. /opt itself
# is root's; the image's /opt/BUILD_INFO is only read, for an install no update
# has touched yet. A record that can't be written fails the run: the panel must
# never show a version the install doesn't have.
set -uo pipefail
RUN=$1 SPACE_BRANCH=$2 COWORK_BRANCH=$3
SPACE=${XO_UPDATE_SPACE_DIR:-/opt/xo-space}
COWORK=${XO_UPDATE_COWORK_DIR:-/opt/xo-cowork/frontend}
SPACE_PORT=${XO_UPDATE_SPACE_PORT:-5002} COWORK_PORT=${XO_UPDATE_COWORK_PORT:-3000}
SPACE_REPO=${XO_UPDATE_SPACE_REPO:-https://github.com/quirq-ai/xo-space.git}
COWORK_REPO=${XO_UPDATE_COWORK_REPO:-https://github.com/sharmasuraj0123/xo-coworker.git}
BUILD_INFO=${XO_UPDATE_BUILD_INFO:-/opt/BUILD_INFO}
RECORD=.xo-install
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
installed() {   # installed <install-dir> <build-info-section> <branch|commit>: what that install runs
    jq -er --arg k "$3" 'if (.branch|type)=="string" and (.commit|type)=="string" then .[$k] else error end' \
        "$1/$RECORD" 2>/dev/null ||
        awk -F= -v s="[$2]" -v k="$3" '$0==s{f=1;next} /^\[/{f=0} f&&$1==k{print $2}' "$BUILD_INFO" 2>/dev/null
}
record() {   # record <install-dir> <branch> <commit>: written beside the files, replaced in one step
    jq -n --arg b "$2" --arg c "$3" --arg t "$(date -u +%FT%TZ)" '{branch:$b, commit:$c, updated_at:$t}' \
        > "$1/$RECORD.tmp" && mv -fT "$1/$RECORD.tmp" "$1/$RECORD"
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
[ "$SPACE_COMMIT" != "$(installed "$SPACE" xo-space commit)" ] && DO_SPACE=1
[ "$COWORK_COMMIT" != "$(installed "$COWORK" xo-coworker commit)" ] && DO_COWORK=1
[ $DO_SPACE$DO_COWORK = 00 ] && finish ok "Already up to date" 0

if [ $DO_COWORK = 1 ]; then
    state prepare "Building the frontend"
    ( cd "$STAGE/cowork" && npm ci --no-audit --no-fund && npm run build ) || before "the frontend build failed"
    NEW_BUILD=$(head -1 "$STAGE/cowork/dist/current")
fi

# --- backend -------------------------------------------------------------------
if [ $DO_SPACE = 1 ]; then
    state backend "Updating the backend to ${SPACE_COMMIT:0:8}"
    rsync -a --delete --exclude=/.git --exclude=/venv --exclude=/.env --exclude="/$RECORD*" \
          --filter='-p __pycache__/' --filter='-p *.pyc' "$STAGE/space/" "$SPACE/" || after "copying the backend failed"
    record "$SPACE" "$SPACE_BRANCH" "$SPACE_COMMIT" ||
        after "the backend's files are now ${SPACE_COMMIT:0:8}, but its version couldn't be recorded in $SPACE/$RECORD"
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
    rsync -a --delete --exclude=/.git --exclude=/dist --exclude=/node_modules --exclude="/$RECORD*" \
          --filter='-p __pycache__/' "$STAGE/cowork/" "$COWORK/" || after "copying the frontend failed"
    { cp -a "$STAGE/cowork/dist/$NEW_BUILD" "$COWORK/dist/.new-$NEW_BUILD" &&
      python3 -I "$COWORK/tools/build/publish.py" "$COWORK/dist/.new-$NEW_BUILD" "$NEW_BUILD"; } ||
        after "publishing the new frontend build failed"
    rm -rf "$COWORK/dist/.new-$NEW_BUILD"
    record "$COWORK" "$COWORK_BRANCH" "$COWORK_COMMIT" ||
        after "the frontend's files are now ${COWORK_COMMIT:0:8}, but its version couldn't be recorded in $COWORK/$RECORD"
    stop "$COWORK_PORT" || after "the old frontend did not stop"
    ( cd "$COWORK" && HOST=127.0.0.1 PORT=$COWORK_PORT XO_API=http://127.0.0.1:$SPACE_PORT \
        exec setsid nohup /usr/bin/python3 serve.py >>"$LOGS/xo-cowork-frontend.log" 2>&1 9>&- ) &
    up "$COWORK_PORT" 30 "http://127.0.0.1:$COWORK_PORT/" ||
        { tail -20 "$LOGS/xo-cowork-frontend.log"; after "the new frontend did not start"; }
    [ "$(curl -fsSI "http://127.0.0.1:$COWORK_PORT/" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-xo-ui-version"{print $2}')" = "$NEW_BUILD" ] ||
        after "the frontend is not serving the new build $NEW_BUILD"
    listener "$COWORK_PORT" > "$LOGS/xo-cowork-frontend.pid"
fi
finish ok "Updated" 0
