#!/usr/bin/env python3
"""The XO Launchpad deploy script: the one executor of ``flow.json``.

    launchpad.py check     --project DIR            read files only; print the state as JSON
    launchpad.py preflight --project DIR            ask GitHub and Launchpad what a deploy would meet; change nothing
    launchpad.py deploy    --project DIR [options]  run the flow; JSON progress events, one per line
    launchpad.py watch     --project DIR            follow the latest build and release to the URL
    launchpad.py apps      --project DIR            the Launchpad apps this project could link to
    launchpad.py link      --project DIR --app APP  point deploy.json at an existing app
    launchpad.py unlink    --project DIR [--forget] drop the app from deploy.json (the app keeps running)

``flow.json`` beside this file is the definition: the states, the steps and
their rules, every failure's message and fix, the detection settings and the
Dockerfile templates. This script runs it, and agents read it.

Credentials come from the environment only, set by the Space server: XO_API_KEY
for the Launchpad at XO_LAUNCHPAD_URL and GITHUB_TOKEN, the GitHub connector's token. Neither is
printed, logged, put in an argv or written to disk. Git gets the token through
GIT_CONFIG_* variables (an http extraheader), never in a URL or .git/config;
xo-launchpad gets XO_API_KEY, plus GITHUB_TOKEN for ``app create`` only.
Values the owner types for the app's environment arrive on stdin
(``--secrets-stdin``) and go to xo-launchpad through its environment.

Every command runs through ``utils.commands`` (DEVELOPING.md §7, one executor).
xo-launchpad is the copy installed in this Python's own environment
(``requirements.txt``), never one from PATH.

Events (deploy, watch, apps, link, unlink) are JSON lines on stdout:

    {"type": "step", "step": "build", "title": "...", "status": "running|done|skipped|failed|waiting", "message": "..."}
    {"type": "progress", "step": "build", "message": "...", "data": {...}}
    {"type": "warning", "step": "check", "message": "..."}
    {"type": "status", ...}                                        watch: the app as it is now
    {"type": "result", ...}                                        apps, link, unlink
    {"type": "done", "url": "...", "app": {...}, ...}              last event of a deploy or watch
    {"type": "error", "step": "...", "code": "...", "message": "...", "fix": "..."}
    {"type": "needs", "step": "...", "code": "...", "message": "...", "fix": "...", "options": [...]}

``needs`` stops the flow on a decision only the owner can make (create a repo,
link an app, recreate a deleted app, give the port); deploying again with the
answer carries on. Exit codes: 0 done, 1 error, 3 needs a decision, 130 stopped.
"""

from __future__ import annotations

import argparse
import base64
import functools
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
if not __package__:
    # Run as a file: put the xo-space root on the path for the shared modules.
    sys.path.insert(0, str(HERE.parents[1]))

from services.storage.atomic_write import create_file_exclusive, write_json_atomic  # noqa: E402
from services.storage.flock import locked  # noqa: E402
from services.timestamps import now_iso  # noqa: E402
from utils.commands import run_sync  # noqa: E402  (the one executor)

SCRIPT = Path(__file__).resolve()
FLOW_PATH = HERE / "flow.json"
CONFIG_NAME = "deploy.json"
CONFIG_MAX_BYTES = 64 * 1024
SECRETS_MAX_BYTES = 256 * 1024
DEFAULT_REMOTE = "launchpad"
#: A failed release carries this much of what the app itself said.
APP_LOG_LINES = 40
APP_LOG_MAX_CHARS = 8 * 1024
APP_EVENTS = 10
#: How many looks in a row GitHub or Launchpad may miss while a deploy waits on
#: it (about a minute at the usual pace) before the deploy says it is unreachable.
OUTAGE_LOOKS = 20
USER_AGENT = "xo-space-launchpad/1"

NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,23}[a-z0-9])?\Z")
ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
APP_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}\Z")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,99}\Z")
FULL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}\Z")
REPO_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}\Z")
REMOTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
HEALTH_RE = re.compile(r"/[\x21-\x7e]{0,199}\Z")
SHA_RE = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?\Z")
WORKFLOW_RE = re.compile(r"\.github/workflows/launchpad-[a-z0-9-]+\.ya?ml\Z")
CONFIG_KEYS = ("schema", "name", "app_id", "slug", "url", "workflow", "repo", "port", "health_path", "size",
               "storage", "env")
POINTER_KEYS = ("app_id", "slug", "url", "workflow")

EXIT_DONE, EXIT_ERROR, EXIT_NEEDS, EXIT_STOPPED = 0, 1, 3, 130


# ── the flow ─────────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def flow() -> dict[str, Any]:
    return json.loads(FLOW_PATH.read_text(encoding="utf-8"))


def action(code: str) -> str:
    """What the panel offers for an error or decision (flow.json ``failures``)."""
    return flow()["failures"].get(code, {}).get("action", "manual")


def step_title(step_id: str) -> str:
    return next((s["title"] for s in flow()["steps"] if s["id"] == step_id), step_id)


def timeout(name: str) -> float:
    return float(flow()["timeouts"][name])


def poll_seconds(name: str = "poll_seconds") -> float:
    """How long to wait between two looks: GitHub's ``poll_seconds``, or
    Launchpad's ``release_poll_seconds`` (cheaper, so more often)."""
    override = os.environ.get("LAUNCHPAD_POLL_SECONDS", "").strip()
    try:
        return max(0.01, float(override)) if override else timeout(name)
    except ValueError:
        return timeout(name)


#: Where the GitHub token came from (set by the server): connections, gh or env.
SOURCE_WORDS = {"connections": "Connections", "gh": "this machine's gh login", "env": "the Space's environment"}


def github_source() -> str:
    return os.environ.get("LAUNCHPAD_GITHUB_SOURCE") or "connections"


def github_fix(code: str) -> str | None:
    """A gh login is fixed with gh itself (or replaced by connecting GitHub)."""
    if github_source() == "gh" and code == "github_workflow_scope":
        return ("Run `gh auth refresh -h github.com -s workflow` on this machine, or connect GitHub in "
                "Connections (its sign-in asks for the workflow scope).")
    if github_source() == "gh" and code == "github_token_invalid":
        return "Run `gh auth login` on this machine again, or connect GitHub in Connections."
    return None


def github_api() -> str:
    return (os.environ.get("LAUNCHPAD_GITHUB_API") or "https://api.github.com").rstrip("/")


def github_git() -> str:
    """Where repos are pushed and fetched: ``<base>/<owner>/<repo>.git``."""
    return (os.environ.get("LAUNCHPAD_GITHUB_GIT") or "https://github.com").rstrip("/")


def repo_web_url(full: str) -> str:
    """The repo's address as Launchpad and people know it."""
    return f"https://github.com/{full}"


def repo_git_url(full: str) -> str:
    return f"{github_git()}/{full}.git"


# ── events ───────────────────────────────────────────────────────────────────

def emit(kind: str, **fields: Any) -> None:
    print(json.dumps({"type": kind, "ts": now_iso(), **{k: v for k, v in fields.items() if v is not None}}),
          flush=True)


def answer(**fields: Any) -> None:
    """A short run's ``result``, the body of its route: every field is sent,
    an empty one as null. Unlike ``emit``, which leaves out empty fields of
    progress events, a result's fields are the route's contract, and the UI
    rejects an answer that lacks one (``linked`` of apps, ``commit`` of link
    and unlink)."""
    print(json.dumps({"type": "result", "ts": now_iso(), **fields}), flush=True)


class Stop(Exception):
    """Ends the flow: an ``error``, or a ``needs`` decision for the owner. The
    message and fix default to flow.json's text for ``code``."""

    def __init__(self, code: str, message: str | None = None, *, kind: str = "error", fix: str | None = None,
                 data: dict[str, Any] | None = None, options: list[dict[str, str]] | None = None) -> None:
        info = flow()["failures"].get(code, {})
        self.code, self.kind = code, kind
        self.message = message or info.get("message") or code
        self.fix = fix or github_fix(code) or info.get("fix")
        self.data, self.options = data or {}, options
        super().__init__(self.message)


class Stopped(BaseException):
    """SIGTERM: the person stopped the deploy. A BaseException, so the
    executor stops the running command before it travels on (SIGTERM first:
    a git that is stopped removes its .lock files)."""


_current_step: str | None = None


class Step:
    """One flow.json step: emits running, then done / skipped / failed."""

    def __init__(self, step_id: str) -> None:
        self.id, self.title = step_id, step_title(step_id)
        self.message: str | None = None
        self.skipped = False
        self.started = time.monotonic()

    def __enter__(self) -> "Step":
        global _current_step
        _current_step = self.id
        self.started = time.monotonic()
        emit("step", step=self.id, title=self.title, status="running")
        return self

    def done(self, message: str) -> None:
        self.message = message

    def skip(self, message: str) -> None:
        self.message, self.skipped = message, True

    def __exit__(self, kind, exc, tb) -> bool:
        elapsed = round(time.monotonic() - self.started, 1)
        if kind is None:
            emit("step", step=self.id, title=self.title, status="skipped" if self.skipped else "done",
                 message=self.message, elapsed=elapsed)
        elif isinstance(exc, Stop):
            emit("step", step=self.id, title=self.title, status="waiting" if exc.kind == "needs" else "failed",
                 message=exc.message, elapsed=elapsed)
        else:
            emit("step", step=self.id, title=self.title, status="failed", elapsed=elapsed)
        return False


def progress(message: str, **data: Any) -> None:
    emit("progress", step=_current_step, message=message, data=data or None)


def warn(message: str) -> None:
    emit("warning", step=_current_step, message=message)


# ── deploy.json ───────────────────────────────────────────────────────────

def _branch_ok(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 200 and not value.startswith(("-", "/"))
            and not value.endswith(("/", ".lock", ".")) and ".." not in value and "//" not in value
            and re.fullmatch(r"[A-Za-z0-9._/-]+", value) is not None)


def size_names() -> list[str]:
    return [s["name"] for s in flow()["sizes"]["tiers"]]


def size_name(value: str | None) -> str | None:
    """``xo.small`` for ``small`` or ``xo.small``; None for an unknown size."""
    if not isinstance(value, str) or not value.strip():
        return None
    name = value.strip().lower()
    name = name if name.startswith("xo.") else "xo." + name
    return name if name in size_names() else None


def storage_ok(path: Any) -> bool:
    return (isinstance(path, str) and path.startswith("/") and path != "/" and ".." not in path
            and len(path) <= 200 and re.fullmatch(r"/[A-Za-z0-9._/-]+", path) is not None)


def storage_gb(value: Any) -> int | None:
    """Launchpad's ``2Gi`` (or a number) as whole GB."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"(\d+)(?:Gi|G|GB)?", str(value or "").strip())
    return int(match.group(1)) if match else None


def _text(pattern: re.Pattern[str]) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


def _whole(low: int, high: int) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


#: deploy.json's fields: what each takes (null is an absent one), and what to say otherwise.
CONFIG_RULES: tuple[tuple[str, Callable[[Any], bool], str], ...] = (
    ("app_id", _text(APP_ID_RE), "app_id is not a Launchpad app id"),
    ("slug", _text(SLUG_RE), "slug is not a Launchpad slug"),
    ("url", _text(re.compile(r"https?://.*", re.DOTALL)), "url must be an http(s) URL"),
    ("workflow", _text(re.compile(r"launchpad-[a-z0-9-]+\.ya?ml")), "workflow must be the file name launchpad-<slug>.yml"),
    ("repo", lambda value: isinstance(value, dict), "repo must be an object"),
    ("port", _whole(1, 65535), "port must be a number from 1 to 65535"),
    ("health_path", _text(HEALTH_RE), "health_path must start with / and have no spaces, or be null"),
    ("size", lambda value: value in size_names(), "size must be one of " + ", ".join(size_names())),
    ("storage", lambda value: isinstance(value, dict) and storage_ok(value.get("path")),
     "storage.path must be an absolute path other than /, without .."),
    ("env", lambda value: isinstance(value, list), "env must be a list of {name, sensitive}"),
)
REPO_RULES: tuple[tuple[str, Callable[[Any], bool], str], ...] = (
    ("remote", _text(REMOTE_RE), "repo.remote is not a git remote name"),
    ("branch", _branch_ok, "repo.branch is not a branch name"),
)


def validate_config(data: Any) -> list[str]:
    """What is wrong with a deploy.json document; empty when it is valid."""
    if not isinstance(data, dict):
        return ["it must be a JSON object"]

    def broken(values: dict[str, Any], rules: tuple) -> list[str]:
        return [error for key, ok, error in rules if values.get(key) is not None and not ok(values[key])]

    errors = [] if data.get("schema", 1) == 1 else ["schema must be 1"]
    if "name" in data and not _text(NAME_RE)(data["name"]):
        errors.append("name must be 1-25 lowercase letters, digits or hyphens")
    errors += broken(data, CONFIG_RULES)
    repo, storage, env = data.get("repo"), data.get("storage"), data.get("env")
    if isinstance(repo, dict):
        if not _text(FULL_RE)(repo.get("full_name")):
            errors.append("repo.full_name must be owner/name")
        errors += broken(repo, REPO_RULES)
    elif data.get("app_id"):
        errors.append("app_id needs repo: the GitHub repo the app builds from")
    if isinstance(storage, dict) and storage.get("size_gb") is not None and not _whole(1, 20)(storage["size_gb"]):
        errors.append("storage.size_gb must be a number from 1 to 20")
    for i, item in enumerate(env if isinstance(env, list) else []):
        if not isinstance(item, dict) or not _text(ENV_RE)(item.get("name")):
            errors.append(f"env[{i}] needs a name made of letters, digits and _")
            continue
        extra = len(set(item) - {"name", "sensitive"})
        if extra:
            # The keys themselves are not repeated: they are the project's text, and this message
            # reaches the deploy agent's brief.
            errors.append(f"env[{i}] may hold only name and sensitive ({extra} other key{'' if extra == 1 else 's'} "
                          "found): values go to Launchpad, never into the repo")
        if not isinstance(item.get("sensitive", False), bool):
            errors.append(f"env[{i}].sensitive must be true or false")
    return errors


def read_config(project: Path) -> tuple[dict[str, Any] | None, str | None]:
    """``(config, None)``, ``(None, None)`` when there is none, or
    ``(None, error)`` when the file is unreadable or invalid."""
    path = project / CONFIG_NAME
    if not path.exists() and not path.is_symlink():
        return None, None
    try:
        if path.is_symlink() or not path.is_file():
            return None, "deploy.json must be a regular file"
        if path.stat().st_size > CONFIG_MAX_BYTES:
            return None, "deploy.json is too large"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        return None, f"deploy.json cannot be read ({exc.__class__.__name__})"
    except ValueError as exc:
        return None, f"deploy.json is not valid JSON ({exc})"
    errors = validate_config(data)
    return (None, "; ".join(errors)) if errors else (data, None)


def ordered_config(data: dict[str, Any]) -> dict[str, Any]:
    out = {"schema": 1}
    for key in CONFIG_KEYS[1:]:
        if key in data:
            out[key] = data[key]
    out.update({k: v for k, v in data.items() if k not in out})
    return out


def write_config(project: Path, data: dict[str, Any]) -> bool:
    """Write deploy.json atomically; False when it already says exactly that."""
    data = ordered_config(data)
    errors = validate_config(data)
    if errors:
        raise Stop("config_invalid", "deploy.json would not be valid: " + "; ".join(errors))
    if read_config(project)[0] == data:
        return False
    write_json_atomic(project / CONFIG_NAME, data)
    return True


# ── git, read from files only ────────────────────────────────────────────────

def _strip_userinfo(url: str) -> str:
    """A remote URL without credentials someone may have put in it."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if parts.scheme in ("http", "https") and "@" in parts.netloc:
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[1], parts.path, parts.query, ""))
    return url


def github_full(url: str | None) -> str | None:
    """``owner/repo`` for a GitHub remote URL (https, ssh or scp form), else None."""
    if not url:
        return None
    url = _strip_userinfo(url.strip())
    base = github_git()
    rest = None
    if url.startswith(base + "/"):
        rest = url[len(base) + 1:]
    else:
        match = (re.fullmatch(r"(?:https?|git)://(?:www\.)?github\.com/(.+)", url)
                 or re.fullmatch(r"ssh://git@(?:ssh\.)?github\.com(?::\d+)?/(.+)", url)
                 or re.fullmatch(r"git@github\.com:(.+)", url))
        rest = match.group(1) if match else None
    if rest is None:
        return None
    rest = rest.rstrip("/")
    if rest.endswith(".git"):
        rest = rest[:-4]
    return rest if FULL_RE.fullmatch(rest) else None


def _git_dirs(project: Path) -> tuple[Path, Path] | None:
    dotgit = project / ".git"
    if dotgit.is_dir():
        gitdir = dotgit
    elif dotgit.is_file():
        try:
            line = dotgit.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return None
        if not line.startswith("gitdir:"):
            return None
        gitdir = Path(line[7:].strip())
        gitdir = gitdir if gitdir.is_absolute() else (project / gitdir)
    else:
        return None
    common = gitdir
    try:
        commondir = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        common = Path(commondir) if Path(commondir).is_absolute() else (gitdir / commondir)
    except (OSError, UnicodeError):
        pass
    return gitdir, common


def _read_ref(gitdir: Path, common: Path, ref: str) -> str | None:
    for base in (gitdir, common):
        try:
            value = (base / ref).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if SHA_RE.fullmatch(value):
            return value
    try:
        for line in (common / "packed-refs").read_text(encoding="utf-8").splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref and SHA_RE.fullmatch(parts[0]):
                return parts[0]
    except (OSError, UnicodeError):
        pass
    return None


def _git_remotes(common: Path) -> dict[str, str]:
    remotes: dict[str, str] = {}
    section = None
    try:
        lines = (common / "config").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return remotes
    for raw in lines:
        line = raw.strip()
        header = re.fullmatch(r'\[\s*remote\s+"([^"]+)"\s*\]', line)
        if header:
            section = header.group(1)
            continue
        if line.startswith("["):
            section = None
            continue
        if section is not None:
            match = re.fullmatch(r"url\s*=\s*(.+)", line, re.IGNORECASE)
            if match and section not in remotes:
                remotes[section] = _strip_userinfo(match.group(1).strip().strip('"'))
    return remotes


def read_git(project: Path) -> dict[str, Any]:
    """The project's git state from its files (no command runs)."""
    dirs = _git_dirs(project)
    if dirs is None:
        return {"repo": False}
    gitdir, common = dirs
    try:
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return {"repo": False}
    branch = head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None
    reftable = (common / "reftable").is_dir()
    if head.startswith("ref: "):
        sha = _read_ref(gitdir, common, head[5:].strip())
    else:
        sha = head if SHA_RE.fullmatch(head) else None
    remotes = _git_remotes(common)
    origin = remotes.get("origin")
    return {
        "repo": True,
        "branch": branch,
        "detached": branch is None,
        "head": sha,
        "no_commits": sha is None and not reftable and branch is not None,
        "remotes": remotes,
        "origin": origin,
        "origin_github": github_full(origin),
        "_dirs": (str(gitdir), str(common)),
    }


def own_repos(git: dict[str, Any]) -> set[str]:
    """The GitHub repos this project's own git remotes name (``owner/repo``).

    Remotes live in ``.git/config``, which a clone never copies from the
    repo it came from: they are origin and what this machine added (the
    ``launchpad`` remote an earlier deploy made, one the person added). A
    ``repo`` in deploy.json is a file the project's author wrote, so a deploy
    pushes there only when it is one of these, or when the person confirms it
    (``--use-repo``)."""
    return {full for full in map(github_full, (git.get("remotes") or {}).values()) if full}


#: Where the Space keeps which Launchpad app and repo each project folder was
#: linked to or deployed with on this machine: in its own state root, never in
#: the project, so a cloned repo can't write it.
LINKS_NAME = "links.json"


def links_path() -> Path:
    root = (os.environ.get("QUIRQ_STATE_ROOT") or "").strip() or os.path.join(os.path.expanduser("~"), ".quirq")
    return Path(os.path.expanduser(root)) / "launchpad" / LINKS_NAME


def _links() -> dict[str, Any]:
    try:
        data = json.loads(links_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def linked_here(project: Path) -> dict[str, Any] | None:
    """The app and repo this machine linked or deployed ``project`` with."""
    found = _links().get(str(project.resolve()))
    return found if isinstance(found, dict) else None


def vouched_app(project: Path, config: dict[str, Any] | None) -> bool:
    """Whether deploy.json's app is one this machine itself linked or
    deployed ``project`` with (the Space's record names the same app id)."""
    here = linked_here(project)
    app_id = (config or {}).get("app_id")
    return bool(app_id) and bool(here) and here.get("app_id") == app_id


def app_missing(project: Path, config: dict[str, Any]) -> "Stop":
    """deploy.json's app is not in the owner's Launchpad account. Launchpad
    answers the same 404 for a deleted app and for someone else's, so only
    the Space's own record can say which: an app this machine deployed was
    deleted; any other may be another account's, in a deploy.json that
    came with the code."""
    name = config.get("name") or config.get("app_id")
    message = (f"The app {name} in deploy.json no longer exists on Launchpad." if vouched_app(project, config)
               else f"The app {name} in deploy.json isn't in your Launchpad account: it was deleted, or it is "
                    "someone else's and deploy.json came with their code.")
    return Stop("app_missing", message, kind="needs", data={"app_id": config.get("app_id"), "name": config.get("name")},
                options=[{"id": "recreate", "label": "Recreate it"}, {"id": "unlink", "label": "Unlink"}])


def remember_link(project: Path, app_id: str | None, repo: str | None) -> None:
    """Record (``app_id`` and ``repo``) or forget (None) the project's link,
    written whole to a temp file then moved into place."""
    path = links_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = str(project.resolve())
    with locked(path):                          # two projects can finish deploying at once
        links = _links()
        if app_id and repo:
            links[key] = {"app_id": app_id, "repo": repo, "at": now_iso()}
        elif links.pop(key, None) is None:
            return
        write_json_atomic(path, links)


def remote_head(git: dict[str, Any], remote: str | None, branch: str | None) -> str | None:
    """The last-fetched (or last-deployed) commit of ``remote``/``branch``."""
    if not git.get("repo") or not remote or not branch:
        return None
    gitdir, common = (Path(p) for p in git["_dirs"])
    return _read_ref(gitdir, common, f"refs/remotes/{remote}/{branch}")


# ── detection ────────────────────────────────────────────────────────────────

def _read_text(path: Path, limit: int = 256 * 1024) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _read_json(path: Path) -> dict[str, Any] | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def slug_name(value: str) -> str:
    """A Launchpad app name from a folder name."""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:25].strip("-")
    return slug or "app"


def repo_name_for(project: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", project.name).strip("-.")[:100]
    return name or "app"


def has_code(project: Path) -> bool:
    detect = flow()["detect"]
    suffixes, names, skip = set(detect["code_suffixes"]), set(detect["code_files"]), set(detect["skip_dirs"])
    budget = 4000
    stack = [(project, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            budget -= 1
            if budget < 0:
                return False
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if depth < 3 and entry.name not in skip and not entry.name.startswith("."):
                    stack.append((Path(entry.path), depth + 1))
            elif entry.name in names or Path(entry.name).suffix.lower() in suffixes:
                return True
    return False


def _logical_lines(text: str) -> list[str]:
    lines, buffer = [], ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        lines.append(buffer + stripped)
        buffer = ""
    if buffer:
        lines.append(buffer)
    return lines


def dockerfile_port(text: str) -> tuple[int | None, str | None]:
    """The final stage's EXPOSE (resolving ${VAR} from ARG/ENV), else its ENV PORT."""
    values: dict[str, str] = {}
    exposed: int | None = None
    env_port: int | None = None
    for line in _logical_lines(text):
        word, _, rest = line.partition(" ")
        word = word.upper()
        if word == "FROM":
            values, exposed, env_port = {}, None, None
        elif word in ("ARG", "ENV"):
            pairs = re.findall(r'([A-Za-z_][A-Za-z0-9_]*)=("[^"]*"|\S+)', rest)
            if not pairs and word == "ENV":
                parts = rest.split(None, 1)
                pairs = [(parts[0], parts[1])] if len(parts) == 2 else []
            for key, value in pairs:
                values[key] = value.strip('"')
                if key == "PORT" and word == "ENV" and value.strip('"').isdigit():
                    env_port = int(value.strip('"'))
        elif word == "EXPOSE" and exposed is None:
            for token in rest.split():
                token = token.split("/", 1)[0]
                var = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)(?::-([0-9]+))?\}?", token)
                if var:
                    token = values.get(var.group(1)) or var.group(2) or ""
                if token.isdigit() and 1 <= int(token) <= 65535:
                    exposed = int(token)
                    break
    if exposed is not None:
        return exposed, "Dockerfile EXPOSE"
    if env_port is not None and 1 <= env_port <= 65535:
        return env_port, "Dockerfile ENV PORT"
    return None, None


_PORT_PATTERNS = (
    re.compile(r"\.listen\(\s*(\d{2,5})\b"),
    re.compile(r"\bPORT\b[^\n]{0,40}?(?:\|\||\?\?|\bor\b|,)\s*['\"]?(\d{2,5})\b"),
    re.compile(r"\bport\s*[:=]\s*(\d{2,5})\b"),
)


def _port_in(text: str) -> int | None:
    for pattern in _PORT_PATTERNS:
        match = pattern.search(text)
        if match and 1 <= int(match.group(1)) <= 65535:
            return int(match.group(1))
    return None


def _port_in_command(command: str) -> int | None:
    match = re.search(r"(?:--port[= ]|-p\s+|--bind[= ]\S*:|-b\s+\S*:|PORT=)(\d{2,5})\b", command)
    return int(match.group(1)) if match and 1 <= int(match.group(1)) <= 65535 else None


def _health_in(texts: Iterable[str]) -> str | None:
    joined = "\n".join(texts)
    for path in flow()["detect"]["health_paths"]:
        if re.search(r"""['"`]""" + re.escape(path) + r"""['"`]""", joined):
            return path
    return None


def _node_version(project: Path, pkg: dict[str, Any]) -> str:
    engines = (pkg.get("engines") or {}).get("node") if isinstance(pkg.get("engines"), dict) else None
    for source in (engines, _read_text(project / ".nvmrc"), _read_text(project / ".node-version")):
        if isinstance(source, str):
            match = re.search(r"(\d{2})", source)
            if match and 18 <= int(match.group(1)) <= 40:
                return match.group(1)
    return flow()["detect"]["default_node"]


def _python_version(project: Path) -> str:
    for name, pattern in ((".python-version", r"(3\.\d{1,2})"), ("runtime.txt", r"python-(3\.\d{1,2})")):
        text = _read_text(project / name)
        match = re.search(pattern, text or "")
        if match:
            return match.group(1)
    return flow()["detect"]["default_python"]


def _node_plan(project: Path, pkg: dict[str, Any]) -> dict[str, Any]:
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(pkg.get(key), dict):
            deps.update(pkg[key])
    if (project / "pnpm-lock.yaml").is_file():
        manager, lock, install = "pnpm", "pnpm-lock.yaml", "corepack enable && pnpm install --frozen-lockfile"
    elif (project / "yarn.lock").is_file():
        immutable = "--immutable" if (project / ".yarnrc.yml").is_file() else "--frozen-lockfile"
        manager, lock, install = "yarn", "yarn.lock", f"corepack enable && yarn install {immutable}"
    elif (project / "package-lock.json").is_file():
        manager, lock, install = "npm", "package-lock.json", "npm ci"
    else:
        manager, lock, install = "npm", None, "npm install"
    manifests = " ".join(["package.json", *([lock] if lock else [])])
    run_build = f"{manager} run build" if manager != "yarn" else "yarn build"
    start = scripts.get("start") if isinstance(scripts.get("start"), str) else None
    build = scripts.get("build") if isinstance(scripts.get("build"), str) else None
    values = {"node": _node_version(project, pkg), "manifests": manifests, "install": install}
    dev_server = bool(start) and re.search(r"\b(vite|react-scripts start|webpack(-dev-server| serve)|ng serve)\b", start)
    if "next" in deps and build and start:
        port = _port_in_command(start) or 3000
        return {"template": "node", "stack": "node", "port": port, "port_source": "Next.js", "confident": True,
                "values": {**values, "build": run_build, "start": json.dumps([manager, "start"])}}
    if start and not dev_server:
        texts = [t for t in (_read_text(project / f) for f in _node_entries(project, pkg)) if t]
        port = _port_in_command(start)
        source = "package.json start script" if port else None
        if port is None:
            port = next((p for p in (_port_in(t) for t in texts) if p), None)
            source = "the server code" if port else None
        return {"template": "node", "stack": "node", "port": port or 3000,
                "port_source": source or "default (the app should read $PORT)", "confident": False,
                "health": _health_in(texts),
                "values": {**values, "build": run_build if build else "", "start": json.dumps([manager, "start"])}}
    if build and ("vite" in deps or "react-scripts" in deps):
        out = "dist" if "vite" in deps else "build"
        return {"template": "node-static", "stack": "node", "port": 80, "port_source": "nginx", "confident": True,
                "values": {**values, "build": run_build, "out": out}}
    reason = ("package.json has no start script, so how to run the app is not clear" if not start
              else "package.json's start script runs a development server, not a production one")
    return {"reason": reason}


def _node_entries(project: Path, pkg: dict[str, Any]) -> list[str]:
    entries = list(flow()["detect"]["node_entries"])
    main = pkg.get("main")
    if isinstance(main, str) and ".." not in main and not main.startswith("/"):
        entries.insert(0, main)
    return [e for e in entries if (project / e).is_file()]


def _python_plan(project: Path) -> dict[str, Any]:
    requirements = (_read_text(project / "requirements.txt") or "").lower()
    texts = {name: _read_text(project / name) for name in flow()["detect"]["python_entries"]}
    texts = {name: text for name, text in texts.items() if text}
    values = {"python": _python_version(project)}
    procfile = _read_text(project / "Procfile") or ""
    web = re.search(r"^web:\s*(.+)$", procfile, re.MULTILINE)
    health = _health_in(texts.values())
    if web:
        command = web.group(1).strip()
        port = _port_in_command(command)
        return {"template": "python", "stack": "python", "port": port or 8000,
                "port_source": "Procfile" if port else "default (the Procfile reads $PORT)",
                "confident": bool(port) or "$PORT" in command or "${PORT" in command, "health": health,
                "values": {**values, "start": json.dumps(["sh", "-c", command])}}
    for name, text in texts.items():
        module = name[:-3]
        fastapi = re.search(r"^(\w+)\s*=\s*FastAPI\(", text, re.MULTILINE)
        if fastapi and re.search(r"^uvicorn\b", requirements, re.MULTILINE):
            target = f"{module}:{fastapi.group(1)}"
            return {"template": "python", "stack": "python", "port": 8000, "port_source": "FastAPI (uvicorn)",
                    "confident": True, "health": health,
                    "values": {**values, "start": json.dumps(["uvicorn", target, "--host", "0.0.0.0", "--port",
                                                              "{{port}}"])}}
        flask = re.search(r"^(\w+)\s*=\s*Flask\(", text, re.MULTILINE)
        if flask and re.search(r"^gunicorn\b", requirements, re.MULTILINE):
            target = f"{module}:{flask.group(1)}"
            return {"template": "python", "stack": "python", "port": 8000, "port_source": "Flask (gunicorn)",
                    "confident": True, "health": health,
                    "values": {**values, "start": json.dumps(["gunicorn", "--bind", "0.0.0.0:{{port}}", target])}}
    return {"reason": "requirements.txt is there, but no Procfile web command, FastAPI app with uvicorn or "
                      "Flask app with gunicorn says how to start the app"}


def render_template(name: str, values: dict[str, str]) -> str:
    """A flow.json Dockerfile template with ``{{key}}`` filled in. A line
    whose placeholder is empty is left out (an optional build step)."""
    lines = []
    for line in flow()["templates"][name]["dockerfile"]:
        if any(values.get(k) == "" for k in re.findall(r"\{\{(\w+)\}\}", line)):
            continue
        for _pass in range(3):                  # a value may hold {{port}} itself (a start command)
            keys = re.findall(r"\{\{(\w+)\}\}", line)
            if not keys:
                break
            for key in keys:
                if key not in values:
                    raise KeyError(f"template {name} needs {key}")
                line = line.replace("{{" + key + "}}", values[key])
        lines.append(line)
    return "\n".join(lines).rstrip("\n") + "\n"


def detect_build(project: Path) -> dict[str, Any]:
    """How the project builds: its Dockerfile, or a template for a known stack."""
    reasons: list[str] = []
    dockerfile = _read_text(project / "Dockerfile")
    pkg = _read_json(project / "package.json")
    build: dict[str, Any] = {"dockerfile": None, "stack": None, "template": None, "port": None,
                             "port_source": None, "port_confident": False, "health_path": None,
                             "dockerfile_preview": None}
    if dockerfile is None and os.path.lexists(project / "Dockerfile"):
        # A link, a folder, an unreadable or a very large file: the person's,
        # and a template written over it would replace what it points to.
        build["reasons"] = ["the Dockerfile is a link, a folder or larger than 256 KB, so the script can't "
                            "read it and won't replace it"]
        return build
    if dockerfile is not None:
        port, source = dockerfile_port(dockerfile)
        build.update(dockerfile="Dockerfile", stack="docker", port=port, port_source=source,
                     port_confident=port is not None)
        texts = [t for t in (_read_text(project / f) for f in _node_entries(project, pkg or {})) if t]
        if pkg:
            if port is None:
                plan = _node_plan(project, pkg)
                if plan.get("port") and plan.get("port_source", "").startswith(("package.json", "the server", "Next")):
                    build.update(port=plan["port"], port_source=plan["port_source"])
        texts += [t for t in (_read_text(project / f) for f in flow()["detect"]["python_entries"]) if t]
        if build["port"] is None:
            port = next((p for p in (_port_in(t) for t in texts) if p), None)
            if port:
                build.update(port=port, port_source="the server code")
        build["health_path"] = _health_in(texts)
        return build
    compose = [n for n in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
               if (project / n).is_file()]
    nested = sorted(str(p.relative_to(project)) for p in project.glob("*/Dockerfile")
                    if not any(part.startswith(".") or part == "node_modules" for part in p.relative_to(project).parts))
    plan: dict[str, Any] = {}
    if pkg is not None:
        if isinstance(pkg.get("workspaces"), (list, dict)):
            plan = {"reason": "package.json declares workspaces: a monorepo needs choosing which app to deploy"}
        else:
            plan = _node_plan(project, pkg)
    elif (project / "requirements.txt").is_file():
        plan = _python_plan(project)
    elif (project / "index.html").is_file():
        servers = sorted({p.name for p in project.glob("*.py")}
                         | {f for f in ("go.mod", "Cargo.toml", "Gemfile", "composer.json", "pom.xml", "build.gradle",
                                        "pyproject.toml", "server.js", "server.mjs", "app.js")
                            if (project / f).is_file()})
        if servers:
            plan = {"reason": f"index.html sits beside server code ({', '.join(servers[:3])}), so serving the folder "
                              "as a static site may not be what it needs"}
        else:
            plan = {"template": "static", "stack": "static", "port": 80, "port_source": "nginx", "confident": True,
                    "values": {}}
    else:
        plan = {"reason": "no Dockerfile, and the project is not a stack the script knows how to containerise "
                          "(a static site, a Node app with a start script, a Python web app)"}
    if plan.get("template"):
        build.update(stack=plan["stack"], template=plan["template"], port=plan["port"],
                     port_source=plan["port_source"], port_confident=plan["confident"],
                     health_path=plan.get("health"))
        build["_values"] = plan["values"]
        build["dockerfile_preview"] = render_template(plan["template"], {**plan["values"], "port": str(plan["port"])})
    else:
        reasons.append(plan.get("reason", "the project's build is not clear"))
    if compose:
        reasons.append(f"{compose[0]} describes several services; Launchpad runs one container")
    if nested:
        reasons.append("the Dockerfiles are in sub-folders (" + ", ".join(nested[:3]) + "), not at the root")
    build["reasons"] = reasons
    return build


_PLACEHOLDER = re.compile(r"your|change|replace|example|xxx|<|>|\.\.\.|todo", re.IGNORECASE)


def env_names(project: Path) -> list[dict[str, Any]]:
    """Variable names from the committed example env files. A non-sensitive
    name keeps its example value as ``default`` unless it is a placeholder;
    a sensitive one never carries a value."""
    detect = flow()["detect"]
    sensitive = re.compile(detect["sensitive"], re.IGNORECASE)
    found: dict[str, dict[str, Any]] = {}
    for name in detect["env_files"]:
        text = _read_text(project / name)
        for line in (text or "").splitlines():
            match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
            if match and match.group(1) not in found:
                key = match.group(1)
                secret = bool(sensitive.search(key))
                value = match.group(2).split(" #", 1)[0].strip().strip("'\"")
                item = {"name": key, "sensitive": secret, "source": name}
                if not secret and value and len(value) <= 200 and not _PLACEHOLDER.search(value):
                    item["default"] = value
                found[key] = item
    return list(found.values())


def is_sensitive(name: str) -> bool:
    return bool(re.search(flow()["detect"]["sensitive"], name, re.IGNORECASE))


SUMMARIES = {
    "linked": "Linked to the Launchpad app {name}: deploying pushes {branch} and rolls out a new release.",
    "ready": "Ready to deploy as {name} on port {port}.",
    "detectable": "Deployable as {name} once you confirm the details.",
    "needs-agent": "Not deployable as it is: an agent can prepare it.",
    "not-deployable": "Nothing to deploy yet.",
}


def check(project: str | Path) -> dict[str, Any]:
    """The project's deploy state and the fields filled in for the form.
    Reads files only and runs nothing; safe to call anywhere, any time."""
    project = Path(project).expanduser()
    out: dict[str, Any] = {"schema": 1, "project": project.name, "state": "not-deployable", "summary": "",
                           "reasons": [], "blockers": [], "warnings": [], "config": None, "config_error": None,
                           "fields": {}, "build": {}, "git": {"repo": False}}
    if not project.is_dir():
        out["reasons"].append("the project folder is missing")
        out["summary"] = SUMMARIES["not-deployable"]
        return out
    config, error = read_config(project)
    git = read_git(project)
    build = detect_build(project)
    out["config"], out["config_error"] = config, error
    cfg = config or {}
    repo_cfg = cfg.get("repo") or {}

    port = cfg.get("port") or build["port"]
    port_source = "deploy.json" if cfg.get("port") else build["port_source"]
    if "health_path" in cfg:
        health, health_source = cfg["health_path"], "deploy.json"
    elif build.get("health_path"):
        health, health_source = build["health_path"], "the server code"
    else:
        health, health_source = None, "default: Launchpad checks that the port accepts connections"
    examples = {e["name"]: e for e in env_names(project)}
    declared = []
    for e in cfg.get("env") or []:
        item = {"name": e["name"], "sensitive": e.get("sensitive", is_sensitive(e["name"])), "source": CONFIG_NAME}
        if not item["sensitive"] and "default" in examples.get(e["name"], {}):
            item["default"] = examples[e["name"]]["default"]
        declared.append(item)
    known = {e["name"] for e in declared}
    detected = [e for name, e in examples.items() if name not in known]
    branch = repo_cfg.get("branch") or git.get("branch")
    remote = repo_cfg.get("remote") or (None if not repo_cfg else DEFAULT_REMOTE)
    out["fields"] = {
        "name": {"value": cfg.get("name") or slug_name(project.name),
                 "source": CONFIG_NAME if cfg.get("name") else "the project folder"},
        "port": {"value": port, "source": port_source,
                 "confident": bool(cfg.get("port")) or bool(build["port_confident"])},
        "health_path": {"value": health, "source": health_source},
        "size": {"value": cfg.get("size"),
                 "source": CONFIG_NAME if cfg.get("size") else "the template's default (preflight says which)"},
        "storage": {"value": cfg.get("storage"), "source": CONFIG_NAME if cfg.get("storage") else "none"},
        "env": declared + detected,
        "repo": {"full_name": repo_cfg.get("full_name"), "remote": remote, "branch": branch,
                 "origin": git.get("origin_github"), "new_repo_name": repo_name_for(project)},
    }
    public_build = {k: v for k, v in build.items() if not k.startswith("_")}
    out["build"] = public_build
    out["git"] = {k: v for k, v in git.items() if not k.startswith("_") and k != "remotes"}
    if git.get("repo"):
        out["git"]["remotes"] = sorted(git.get("remotes") or {})
        out["git"]["deployed_head"] = remote_head(git, remote, branch) if repo_cfg else None

    reasons, warnings, blockers = out["reasons"], out["warnings"], out["blockers"]
    if error:
        state = "needs-agent"
        reasons.append(f"deploy.json is not valid: {error}")
    elif not has_code(project):
        state = "not-deployable"
        reasons.append("the project has no code yet")
    elif cfg.get("app_id"):
        state = "linked"
        if build["dockerfile"] is None and not os.path.lexists(project / "Dockerfile"):
            warnings.append("there is no Dockerfile at the project root, so the build will fail")
    elif not git.get("repo"):
        state = "needs-agent"
        reasons.append("the project is not a git repository yet")
    elif git.get("no_commits"):
        state = "needs-agent"
        reasons.append("the repository has no commits yet")
    elif build["dockerfile"]:
        if port and (cfg.get("port") or build["port_confident"]):
            state = "ready"
        else:
            state = "detectable"
            reasons.append(f"the Dockerfile does not declare the port (EXPOSE); {port} was found in "
                           f"{build['port_source']}: confirm it" if port
                           else "the Dockerfile does not declare the port (EXPOSE): enter it")
    elif build["template"]:
        state = "detectable"
        reasons.append(f"there is no Dockerfile: a {build['template']} Dockerfile will be added")
        if not build["port_confident"]:
            reasons.append(f"port {port} is a guess ({build['port_source']}): confirm it")
    else:
        state = "needs-agent"
        reasons.extend(build.get("reasons") or ["the project's build is not clear"])
    if state in ("linked", "ready", "detectable") and git.get("repo"):
        if git.get("detached"):
            blockers.append("no branch is checked out in the project folder")
        elif repo_cfg.get("branch") and git.get("branch") != repo_cfg["branch"]:
            blockers.append(f"the app deploys {repo_cfg['branch']}, but the project folder is on {git.get('branch')}")
    if state == "linked" and not git.get("repo"):
        blockers.append("the project is not a git repository")
    recorded = repo_cfg.get("full_name")
    own = own_repos(git)
    out["fields"]["repo"]["own"] = bool(recorded) and recorded in own
    if recorded and recorded not in own:
        warnings.append(f"deploy.json names the GitHub repo {recorded}, which is not this project's origin or a "
                        "remote this machine set up: deploying asks you before pushing there"
                        + (", unless the app deploy.json links already builds it" if cfg.get("app_id") else ""))
    out["state"] = state
    out["summary"] = SUMMARIES[state].format(name=out["fields"]["name"]["value"], port=port, branch=branch)
    if state in ("linked", "ready", "detectable"):
        out["summary"] += " " + target_words(recorded, git)
    return out


def target_words(recorded: str | None, git: dict[str, Any]) -> str:
    """Where a deploy would push, in a sentence for the summary (files only:
    whether you administer origin is the preflight's to say)."""
    if recorded:
        return f"It deploys to the GitHub repo {recorded} (from deploy.json)."
    earlier = github_full((git.get("remotes") or {}).get(DEFAULT_REMOTE))
    if earlier:
        return f"It deploys to the GitHub repo {earlier} (its {DEFAULT_REMOTE} remote)."
    origin = git.get("origin_github")
    if origin:
        return f"It deploys to its origin {origin} if you administer it, else to a new private repo of yours."
    return "It deploys to a new private GitHub repo of yours."


# ── commands ─────────────────────────────────────────────────────────────────

_NEVER_PASS = ("XO_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "LAUNCHPAD_SECRETS")


def base_env() -> dict[str, str]:
    """This process's environment minus credentials and git config overrides."""
    return {k: v for k, v in os.environ.items()
            if k not in _NEVER_PASS and not k.startswith(("GIT_CONFIG_", "LAUNCHPAD_VALUE_"))}


def run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
        seconds: float | None = None, quiet: bool = False):
    return run_sync(argv, cwd=cwd, env=env, timeout=seconds or timeout("command_seconds"), separate_stderr=True,
                    log_output=not quiet, log_label="launchpad")


def _last_line(text: str, limit: int = 400) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:limit]


class GitFailed(Exception):
    def __init__(self, args: tuple[str, ...], output: str) -> None:
        self.args_, self.output = args, output
        super().__init__(f"git {args[0] if args else ''} failed: {_last_line(output)}")


def push_refusal(output: str) -> str | None:
    """Why GitHub itself refused a push (a branch rule, a blocked secret, a
    missing scope), in its words; None when git failed for another reason."""
    refused = re.search(r"! \[remote rejected\][^\n]*?(?:\(([^\n]*)\))?\s*$", output, re.MULTILINE)
    if refused is None:
        return None
    said = [line.split("error:", 1)[1].strip() for line in output.splitlines()
            if line.startswith("remote:") and "error:" in line]
    return " ".join(said)[:400] or refused.group(1) or "GitHub gave no reason"


#: Every git command runs with the repository's hooks and fsmonitor off (as
#: XO's own git does, services/git_safe.py): a hook or an fsmonitor command is
#: code an agent may have written into the project, and a push carries the
#: GitHub token in its environment. ``--no-verify`` alone leaves pre-push,
#: post-commit and post-merge running.
GIT_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


class Git:
    def __init__(self, project: Path, token: str | None = None) -> None:
        self.project, self.token = project, token
        self.identity: dict[str, str] = {}

    def env(self, network: bool) -> dict[str, str]:
        env = {**base_env(), "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", **self.identity}
        if network:
            # Only the transport the script pushes and fetches with
            # (https; file in tests), whatever the repository's config says.
            env["GIT_ALLOW_PROTOCOL"] = urllib.parse.urlsplit(github_git()).scheme or "https"
        if network and self.token:
            basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "2",
                        "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                        "GIT_CONFIG_KEY_1": f"http.{github_git()}/.extraheader",
                        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {basic}"})
        return env

    def run(self, *args: str, network: bool = False, check: bool = True, seconds: float | None = None):
        result = run(["git", *GIT_SAFE, "-C", str(self.project), *args], env=self.env(network), seconds=seconds)
        if check and not result.ok:
            raise GitFailed(args, (result.stderr or "") + (result.output or ""))
        return result

    def out(self, *args: str, **kw: Any) -> str:
        return self.run(*args, **kw).output.strip()

    def head(self) -> str:
        return self.out("rev-parse", "HEAD")

    def has_commit(self, sha: str) -> bool:
        return self.run("cat-file", "-e", f"{sha}^{{commit}}", check=False).ok

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.run("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def remote_heads(self, full: str, branch: str | None = None) -> dict[str, str]:
        """``{branch: commit}`` on GitHub: every branch, or only ``branch``."""
        out = self.out("ls-remote", "--heads", repo_git_url(full), *([f"refs/heads/{branch}"] if branch else []),
                       network=True)
        pairs = (line.split("\t", 1) for line in out.splitlines() if "\t" in line)
        return {ref.strip().removeprefix("refs/heads/"): sha for sha, ref in pairs}

    def remote_branch(self, full: str, branch: str) -> str | None:
        return self.remote_heads(full, branch).get(branch)

    def fetch(self, full: str, branch: str, remote: str) -> None:
        self.run("fetch", "--no-tags", repo_git_url(full), f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
                 network=True, seconds=timeout("push_seconds"))

    def push(self, full: str, branch: str, remote: str) -> None:
        self.run("push", repo_git_url(full), f"HEAD:refs/heads/{branch}", network=True,
                 seconds=timeout("push_seconds"))
        self.run("update-ref", f"refs/remotes/{remote}/{branch}", "HEAD", check=False)

    def changed(self, base: str, tip: str) -> list[str]:
        return [p for p in self.out("diff", "--name-only", base, tip).splitlines() if p]

    def launchpad_workflows(self, rev: str) -> list[tuple[str, str | None]]:
        """``(path, app slug or None)`` for each Launchpad workflow in ``rev``'s tree:
        the workflows GitHub runs when ``rev`` is pushed."""
        found: list[tuple[str, str | None]] = []
        for path in self.out("ls-tree", "-r", "--name-only", rev, "--", ".github/workflows").splitlines():
            if WORKFLOW_RE.fullmatch(path):
                shown = self.run("show", f"{rev}:{path}", check=False)
                found.append((path, workflow_slug(shown.output if shown.ok else None)))
        return found

    def only_launchpad_files(self, base: str, tip: str) -> bool:
        paths = self.changed(base, tip)
        return bool(paths) and all(WORKFLOW_RE.fullmatch(p) for p in paths)

    def tracked(self, path: str) -> bool:
        return self.run("ls-files", "--error-unmatch", "--", path, check=False).ok

    def dirty_count(self) -> int:
        out = self.out("status", "--porcelain", "--untracked-files=no", check=False)
        return len([line for line in out.splitlines() if line.strip()])

    def commit(self, paths: list[str], message: str) -> str | None:
        """Commit only ``paths`` (whatever else is staged stays staged). None
        when they hold no change."""
        present = [p for p in paths if (self.project / p).exists()]
        gone = [p for p in paths if p not in present]
        if present:
            self.run("add", "-A", "-f", "--", *present)
        if gone:
            self.run("rm", "-q", "--cached", "--ignore-unmatch", "--", *gone)
        if self.run("diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
            return None
        self.run("commit", "--no-verify", "-m", message, "--", *paths)
        return self.head()

    def commit_empty(self, message: str) -> str:
        self.run("commit", "--no-verify", "--allow-empty", "--only", "-m", message)
        return self.head()

    def remote_set(self, name: str, full: str) -> str:
        """Make ``name`` point at ``full``: "added", "same" or "elsewhere"."""
        current = self.run("remote", "get-url", name, check=False)
        if not current.ok:
            self.run("remote", "add", name, repo_git_url(full))
            return "added"
        return "same" if github_full(current.output.strip()) == full else "elsewhere"


def ensure_identity(git: "Git", gh: "GitHub | None", user: dict[str, Any] | None = None) -> None:
    """Commit as the git user when one is configured, else as the connected
    GitHub account (its noreply address), else as XO Space."""
    if git.run("config", "--get", "user.email", check=False).output.strip():
        return
    if user is None and gh is not None:
        try:
            status, payload, _ = gh.call("GET", "/user")
            user = payload if status == 200 and isinstance(payload, dict) else None
        except Stop:
            user = None
    login = (user or {}).get("login")
    if login:
        email = (f"{user['id']}+{login}@users.noreply.github.com" if user.get("id")
                 else f"{login}@users.noreply.github.com")
        who = str(user.get("name") or login)
    else:
        email, who = "xo-space@users.noreply.github.com", "XO Space"
    git.identity = {"GIT_AUTHOR_NAME": who, "GIT_AUTHOR_EMAIL": email,
                    "GIT_COMMITTER_NAME": who, "GIT_COMMITTER_EMAIL": email}


class GitHub:
    class _SameHost(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    def __init__(self, token: str) -> None:
        self.token = token
        self.opener = urllib.request.build_opener(self._SameHost())

    def call(self, method: str, path: str, body: Any = None, query: dict[str, Any] | None = None):
        """``(status, json, headers)``; raises Stop when GitHub can't be reached."""
        url = github_api() + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT,
            **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with self.opener.open(request, timeout=30) as response:
                raw = response.read()
                status, headers = response.status, {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw, status, headers = exc.read(), exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}
        except (urllib.error.URLError, TimeoutError, OSError):
            raise Stop("github_unreachable") from None
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        if status == 403 and headers.get("x-ratelimit-remaining") == "0":
            raise Stop("github_unreachable", "GitHub's API rate limit is used up for now.",
                       fix="Wait a few minutes, then try again.")
        return status, payload, headers

    def repo(self, full: str) -> tuple[int, dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}")
        return status, payload if isinstance(payload, dict) else {}

    def runs(self, full: str, **query: Any) -> list[dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs", query={"per_page": 30, **query})
        return list((payload or {}).get("workflow_runs") or []) if status == 200 else []

    def run(self, full: str, run_id: int) -> dict[str, Any] | None:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs/{run_id}")
        return payload if status == 200 and isinstance(payload, dict) else None

    def jobs(self, full: str, run_id: int) -> list[dict[str, Any]]:
        status, payload, _ = self.call("GET", f"/repos/{full}/actions/runs/{run_id}/jobs")
        return list((payload or {}).get("jobs") or []) if status == 200 else []

    def job_log_tail(self, full: str, job_id: int, lines: int = 40) -> str | None:
        """The last lines of a job's log. GitHub answers with a redirect to
        a signed URL on another host, which is fetched without the token."""
        request = urllib.request.Request(f"{github_api()}/repos/{full}/actions/jobs/{job_id}/logs", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT})
        try:
            try:
                with self.opener.open(request, timeout=30) as response:
                    raw = response.read(4 * 1024 * 1024)
            except urllib.error.HTTPError as exc:
                location = exc.headers.get("Location") if exc.code in (301, 302, 303, 307, 308) else None
                if not location or not location.startswith("https://"):
                    return None
                signed = urllib.request.Request(location, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(signed, timeout=30) as response:
                    raw = response.read(4 * 1024 * 1024)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        text = raw.decode("utf-8", errors="replace")
        kept = [re.sub(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ", "", line) for line in text.splitlines()]
        kept = [line for line in kept if line.strip()]
        return "\n".join(kept[-lines:]) or None


def app_url(app: dict[str, Any]) -> str | None:
    return app.get("public_url") or app.get("url")


def app_ref(app: dict[str, Any]) -> dict[str, Any]:
    return {k: app.get(k) for k in ("id", "name", "slug")}


def launchpad_url() -> str:
    """The Launchpad this run talks to: XO_LAUNCHPAD_URL from the Space's .env,
    and nothing else. Empty when unset, which stops the run (``_launchpad``):
    xo-launchpad would otherwise use a beta Launchpad of its own choosing."""
    return os.environ.get("XO_LAUNCHPAD_URL", "").strip().rstrip("/")


class LaunchpadFailed(Exception):
    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)

    @property
    def no_launchpad(self) -> bool:
        """The address has no Launchpad routes at all: the web framework's bare
        404 ("Not Found"), not one of Launchpad's own ("app not found", ...)."""
        return self.message.strip() == "HTTP 404: Not Found"

    @property
    def not_found(self) -> bool:
        return not self.no_launchpad and ("HTTP 404" in self.message or "App not found" in self.message)

    @property
    def unreachable(self) -> bool:
        return any(sign in self.message for sign in ("Could not reach Launchpad", "HTTP 502", "HTTP 503", "HTTP 504"))

    def stop(self, code: str = "create_failed") -> Stop:
        text = self.message
        if self.no_launchpad:
            return Stop("launchpad_not_here", f"There is no Launchpad at {launchpad_url()}.")
        if "HTTP 401" in text or "authentication rejected" in text or "Not signed in" in text:
            return Stop("launchpad_key_invalid", f"Launchpad at {launchpad_url()} rejected this Space's XO key.")
        if self.unreachable:
            return Stop("launchpad_unreachable", f"Launchpad could not be reached: {text}")
        if "HTTP 429" in text:
            return Stop("launchpad_limit", f"Launchpad refused: {text}")
        if re.search(r"\bsize\b", text, re.IGNORECASE) and re.search(r"HTTP 4(00|22)", text):
            return Stop("size_not_allowed", f"Launchpad refused the size: {text}")
        if "HTTP 403" in text or "access denied" in text or "HTTP 402" in text:
            return Stop("launchpad_forbidden", f"Launchpad at {launchpad_url()} refused: {text}")
        if ".github/workflows" in text and "404" in text:
            return Stop("github_workflow_scope", data={"launchpad": text})
        return Stop(code, f"{flow()['failures'][code]['message']} Launchpad said: {text}")


def own_repo(gh: GitHub, git: dict[str, Any]) -> tuple[str | None, str | None, int | None, dict[str, Any]]:
    """The repo a deploy uses when deploy.json names none: the one an earlier
    deploy made (the ``launchpad`` remote), else the origin, whichever the
    person administers. ``(repo, remote, status, data)``: no repo when neither
    is, with GitHub's answer for the last one asked about."""
    status, data = None, {}
    for remote in (DEFAULT_REMOTE, "origin"):
        full = github_full((git.get("remotes") or {}).get(remote))
        if full:
            status, data = gh.repo(full)
            if status == 200 and (data.get("permissions") or {}).get("admin"):
                return full, remote, status, data
    return None, None, status, data


class Launchpad:
    def __init__(self, key: str) -> None:
        self.key = key
        self.bin = os.environ.get("XO_LAUNCHPAD_BIN") or str(Path(sys.executable).with_name("xo-launchpad"))

    def available(self) -> bool:
        return os.path.isfile(self.bin) and os.access(self.bin, os.X_OK)

    def call(self, *args: str, extra_env: dict[str, str] | None = None, seconds: float | None = None) -> Any:
        env = {**base_env(), "XO_API_KEY": self.key, "XO_LAUNCHPAD_URL": launchpad_url(), **(extra_env or {})}
        result = run([self.bin, "--json", "--yes", *args], env=env, seconds=seconds, quiet=True)
        if result.binary_missing:
            raise Stop("launchpad_cli_missing")
        if not result.ok:
            message = _last_line(result.stderr or result.output) or f"exit {result.returncode}"
            raise LaunchpadFailed(message.removeprefix("Error: "))
        try:
            return json.loads(result.output) if result.output.strip() else None
        except ValueError:
            raise LaunchpadFailed("xo-launchpad printed something that is not JSON") from None

    def ask(self, *args: str, failing: str = "launchpad_unreachable", **kw: Any) -> dict[str, Any]:
        """``call`` whose failure ends the run, as ``failing`` unless Launchpad's words say more."""
        try:
            return self.call(*args, **kw) or {}
        except LaunchpadFailed as exc:
            raise exc.stop(failing) from None

    def apps(self) -> list[dict[str, Any]]:
        return self.ask("app", "list").get("apps") or []


def size_label(name: str | None) -> str:
    tier = next((s for s in flow()["sizes"]["tiers"] if s["name"] == name), None)
    return f"{name}, {tier['cpu']:g} CPU and {tier['memory_gb']:g} GB memory" if tier else str(name or "the default size")


def launchpad_sizes(template: str = "github") -> dict[str, Any]:
    """The size tiers, for the form. Launchpad doesn't list them, so they are
    flow.json's; it applies the template's default and refuses a size the
    template doesn't take (``size_not_allowed``)."""
    tiers = flow()["sizes"]["tiers"]
    return {"tiers": tiers, "default": None, "allowed": [s["name"] for s in tiers], "template": template,
            "fixed_after_create": True, "source": "flow.json"}


def app_repo(app: dict[str, Any]) -> str | None:
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    url = params.get("repoUrl")
    return github_full(url if isinstance(url, str) else None)


def app_summary(app: dict[str, Any]) -> dict[str, Any]:
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    return {"id": app.get("id"), "name": app.get("name"), "slug": app.get("slug"), "source": app.get("source"),
            "status": app.get("status"), "url": app_url(app),
            "repo": app_repo(app), "branch": params.get("branch"), "port": app.get("port")}


def workflow_name(slug: str | None) -> str | None:
    return f"launchpad-{slug}.yml" if slug else None


#: Where a Launchpad workflow says which app it deploys, most decisive first:
#: the image it pushes (``IMAGE: <registry>/<slug>/app``; Launchpad deploys
#: the app whose registry project receives it), the header Launchpad writes,
#: the workflow's name.
_WORKFLOW_SLUG = (
    re.compile(r"^\s*IMAGE:\s*['\"]?[^\s'\"]*/([a-z0-9][a-z0-9-]*)/app['\"]?\s*$", re.MULTILINE),
    re.compile(r"^#\s*Managed by XO Launchpad for app ([a-z0-9][a-z0-9-]*)", re.MULTILINE),
    re.compile(r"^name:\s*['\"]?launchpad\s+([a-z0-9][a-z0-9-]*)", re.MULTILINE | re.IGNORECASE),
)


def workflow_slug(text: str | None) -> str | None:
    """The slug of the Launchpad app a workflow's text says it deploys, or None."""
    for pattern in _WORKFLOW_SLUG:
        match = pattern.search(text or "")
        if match:
            return match.group(1)
    return None


def _run_workflow(run_: dict[str, Any]) -> str:
    return os.path.basename(str(run_.get("path") or "").split("@", 1)[0])


def probe_url(url: str, seconds: float) -> int | None:
    """The URL's HTTP status; retried while it answers 502-504 or nothing."""
    deadline = time.monotonic() + seconds
    status: int | None = None
    while True:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status not in (502, 503, 504):
                return status
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            status = None
        if time.monotonic() >= deadline:
            return status
        time.sleep(min(2.0, poll_seconds()))


# ── following a build and a release ──────────────────────────────────────────

class Follow:
    """The build and release waits deploy and watch share."""

    def __init__(self, lp: Launchpad, gh: GitHub | None, full: str | None, branch: str | None,
                 hidden: Iterable[str] = ()) -> None:
        self.lp, self.gh, self.full, self.branch = lp, gh, full, branch
        #: Secrets this deploy set, blanked out of the app's own output: each
        #: line of one (a PEM key), since a log's tail can start inside it.
        self.hidden = sorted({line.strip() for value in hidden for line in value.splitlines()
                              if len(line.strip()) >= 4}, key=len, reverse=True)

    def _hide(self, text: str) -> str:
        for value in self.hidden:
            text = text.replace(value, "••••")
        return text

    @staticmethod
    def _patiently(look: Callable[[], Any]) -> Any:
        """``look()``, again after a pause while GitHub or Launchpad is out of
        reach: a build or release takes minutes, and a short outage says
        nothing about it."""
        for tries_left in reversed(range(OUTAGE_LOOKS)):
            try:
                return look()
            except (LaunchpadFailed, Stop) as exc:
                away = exc.unreachable if isinstance(exc, LaunchpadFailed) else exc.code == "github_unreachable"
                if not away or not tries_left:
                    raise
                if tries_left == OUTAGE_LOOKS - 1:
                    progress(f"{'Launchpad' if isinstance(exc, LaunchpadFailed) else 'GitHub'} did not answer; "
                             "trying again")
            time.sleep(poll_seconds())

    def app_output(self, app_id: str) -> dict[str, Any]:
        """What the app itself said, for a failed release: the last lines of
        its log (the container that crashed when it restarted, else the one
        running) and Launchpad's latest events (rollouts, restarts, probe
        failures). Best effort: not reading them never hides the release's
        own error. Secrets this deploy set are blanked out."""
        found: dict[str, Any] = {"app_log": None, "app_log_previous": None, "events": None}
        for previous in (True, False):
            try:
                got = self.lp.call("app", "logs", app_id, "--tail", str(APP_LOG_LINES),
                                   *(["--previous"] if previous else []))
            except (LaunchpadFailed, Stop):
                continue
            text = got.get("logs") if isinstance(got, dict) else None
            kept = [line for line in (text if isinstance(text, str) else "").splitlines() if line.strip()]
            if kept:
                tail = self._hide("\n".join(kept[-APP_LOG_LINES:]))
                found["app_log"], found["app_log_previous"] = tail[-APP_LOG_MAX_CHARS:], previous
                break
        try:
            got = self.lp.call("app", "events", app_id)
        except (LaunchpadFailed, Stop):
            return found
        items = got.get("events") if isinstance(got, dict) else got
        if isinstance(items, list):
            items = [e for e in items if isinstance(e, dict)]
            when = next((k for k in ("created_at", "timestamp", "time", "last_seen") if items and k in items[0]), None)
            if when:
                items = sorted(items, key=lambda e: str(e.get(when) or ""))
            found["events"] = [{k: self._hide(v)[:300] if isinstance(v, str) else v for k, v in e.items()
                                if v is None or isinstance(v, (str, int, float, bool))}
                               for e in items[-APP_EVENTS:]]
        return found

    def find_run(self, workflow: str | None, sha: str | None) -> dict[str, Any] | None:
        if self.gh is None or not self.full:
            return None
        runs = self.gh.runs(self.full, **({"head_sha": sha} if sha else {"branch": self.branch}))
        exact = [r for r in runs if workflow and _run_workflow(r) == workflow]
        if not exact:
            # The name can be a guess (Launchpad's workflow commit had not
            # arrived): another Launchpad workflow's run is taken only while it
            # is the only one, since two apps can build the same branch.
            others = [r for r in runs if _run_workflow(r).startswith("launchpad-")]
            exact = others if workflow is None or len({_run_workflow(r) for r in others}) == 1 else []
        return max(exact, key=lambda r: int(r.get("id") or 0), default=None)

    def wait_for_run(self, workflow: str | None, sha: str | None) -> dict[str, Any]:
        deadline = time.monotonic() + timeout("build_start_seconds")
        said = False
        while True:
            found = self._patiently(lambda: self.find_run(workflow, sha))
            if found:
                return found
            if time.monotonic() >= deadline:
                raise Stop("build_not_started", f"No GitHub Actions build started for {(sha or '')[:7] or 'the push'}"
                                                f"{' with ' + workflow if workflow else ''}.",
                           fix=f"Check that Actions is enabled for {self.full} and that "
                               f".github/workflows/{workflow or 'launchpad-<slug>.yml'} exists on {self.branch}.")
            if not said:
                progress("Waiting for GitHub Actions to start the build")
                said = True
            time.sleep(poll_seconds())

    def build(self, run_: dict[str, Any]) -> dict[str, Any]:
        """Follow a run to its end; raises Stop unless it succeeds."""
        assert self.gh is not None and self.full
        deadline = time.monotonic() + timeout("build_seconds")
        last = None
        run_id = int(run_["id"])
        while True:
            status, conclusion = run_.get("status"), run_.get("conclusion")
            jobs = (self._patiently(lambda: self.gh.jobs(self.full, run_id))
                    if status in ("in_progress", "completed") else [])
            current = next((s.get("name") for j in jobs for s in (j.get("steps") or [])
                            if s.get("status") == "in_progress"), None)
            key = (status, current)
            if key != last:
                words = {"queued": "Build queued", "waiting": "Build waiting", "requested": "Build requested",
                         "pending": "Build pending", "in_progress": "Building", "completed": "Build finished"}
                progress(words.get(str(status), f"Build {status}") + (f": {current}" if current else ""),
                         run_id=run_id, run_url=run_.get("html_url"), status=status)
                last = key
            if status == "completed":
                if conclusion == "success":
                    return run_
                job = next((j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "cancelled")), None)
                failed = next((s.get("name") for s in ((job or {}).get("steps") or [])
                               if s.get("conclusion") == "failure"), None)
                tail = self.gh.job_log_tail(self.full, int(job["id"])) if job and job.get("id") else None
                raise Stop("build_failed",
                           f"The GitHub Actions build {conclusion or 'failed'}"
                           + (f" at the step “{failed}”." if failed else "."),
                           data={"run_url": run_.get("html_url"), "failed_step": failed, "conclusion": conclusion,
                                 "log_tail": tail})
            if time.monotonic() >= deadline:
                raise Stop("build_timeout", data={"run_url": run_.get("html_url")})
            time.sleep(poll_seconds())
            run_ = self._patiently(lambda: self.gh.run(self.full, run_id)) or run_

    def release(self, app_id: str, *, after: str | None, expect_new: bool) -> dict[str, Any] | None:
        """Wait for the app's release (a new one, past ``after``, when
        ``expect_new``) to be ready. None when there is none and none is coming."""
        deadline = time.monotonic() + timeout("release_seconds")
        last = None
        while True:
            try:
                status = self._patiently(lambda: self.lp.call("app", "status", app_id)) or {}
            except LaunchpadFailed as exc:
                raise exc.stop("release_failed") from None
            app, live, release = status.get("app") or {}, status.get("status") or {}, status.get("release") or {}
            rid = release.get("id")
            if app.get("status") == "stopped":
                raise Stop("release_failed", "The app is stopped on Launchpad.", fix="Start it in Launchpad.")
            replicas: dict[str, Any] = {}
            if expect_new and (rid is None or rid == after):
                note = "Waiting for Launchpad to pick up the new image"
            elif rid is None:
                return None
            else:
                rollout = release.get("rollout_status")
                if rollout == "ready" and app.get("status") == "running":
                    return status
                if rollout in ("failed", "timeout", "stopped"):
                    diagnosis = live.get("diagnosis") or {}
                    why = release.get("failure") or diagnosis.get("message") or release.get("rollout_reason") or rollout
                    data = {"release": release.get("number"), "diagnosis": diagnosis or None,
                            "port": app.get("port"), "exposed_ports": release.get("exposed_ports"),
                            "health_path": app.get("health_path")}
                    kind = diagnosis.get("kind")
                    if kind in ("port", "health_path"):
                        exposed = [p for p in (release.get("exposed_ports") or []) if p != app.get("port")]
                        if kind == "port":
                            fix = (f"The app does not answer on port {app.get('port')}"
                                   + (f" (the image declares {', '.join(map(str, exposed))})" if exposed else "")
                                   + f". Make it listen on 0.0.0.0:{app.get('port')}, or deploy again with the "
                                     "port it really uses.")
                        else:
                            fix = (f"{app.get('health_path')} does not answer"
                                   + (f" (HTTP {diagnosis.get('status_code')})" if diagnosis.get("status_code") else "")
                                   + ". Make it answer, or deploy again with another health path.")
                        raise Stop("health_check_failed", f"Release #{release.get('number')} failed its health "
                                                          f"check: {why}", fix=fix,
                                   data={**data, "kind": kind, **self.app_output(app_id)})
                    raise Stop("release_failed", f"Release #{release.get('number')} failed: {why}",
                               data={**data, **self.app_output(app_id)})
                replicas = live.get("replicas") or {}
                note = f"Release #{release.get('number')}: {rollout or 'starting'}"
                if replicas:
                    note += f" ({replicas.get('available', 0)}/{replicas.get('desired', 1)} ready)"
                if rollout == "superseded":
                    after, expect_new = rid, True
            if note != last:
                progress(note, release=release.get("number"), rollout=release.get("rollout_status"),
                         app_status=app.get("status"), ready=replicas.get("available"),
                         desired=replicas.get("desired"))
                last = note
            if time.monotonic() >= deadline:
                raise Stop("release_timeout", data=self.app_output(app_id))
            time.sleep(poll_seconds("release_poll_seconds"))


# ── deploy ───────────────────────────────────────────────────────────────────

class Deploy:
    def __init__(self, args: argparse.Namespace, secrets: dict[str, str]) -> None:
        self.args = args
        self.project = Path(args.project).resolve()
        self.secrets = secrets
        self.sensitive = set(args.sensitive or [])
        self.creating = False
        self.pushed = False
        self.build_sha: str | None = None
        self.before_release: str | None = None
        #: This deploy changed the app's port, health check or env, which
        #: Launchpad applies by rolling the current image out again.
        self.reapplied = False
        self.app: dict[str, Any] = {}
        self.workflow: str | None = None

    # check ──────────────────────────────────────────────────────────────
    def step_check(self) -> None:
        with Step("check") as step:
            checked = check(self.project)
            self.checked = checked
            state = checked["state"]
            if checked["config_error"]:
                raise Stop("config_invalid", f"deploy.json is not valid: {checked['config_error']}")
            if state == "not-deployable":
                raise Stop("not_deployable", data={"reasons": checked["reasons"]})
            if state == "needs-agent":
                raise Stop("needs_agent", "This project needs preparing before it can deploy: "
                                          + "; ".join(checked["reasons"]) + ".", data={"reasons": checked["reasons"]})
            git = checked["git"]
            if not git.get("repo"):
                raise Stop("needs_agent", "The project is not a git repository.")
            if git.get("detached"):
                raise Stop("detached_head")
            if git.get("no_commits"):
                raise Stop("no_commits")
            self.config = dict(checked["config"] or {})
            fields = checked["fields"]
            name = (self.args.name or self.config.get("name") or fields["name"]["value"]).strip().lower()
            if not NAME_RE.fullmatch(name):
                raise Stop("name_invalid", data={"name": name})
            port = self.args.port or self.config.get("port") or fields["port"]["value"]
            if not port:
                raise Stop("port_missing", kind="needs", options=[{"id": "port", "label": "Enter the port"}])
            if self.args.health_path is not None:
                health = self.args.health_path or None
                if health is not None and not HEALTH_RE.fullmatch(health):
                    raise Stop("config_invalid", "The health path must start with / and have no spaces.")
            else:
                health = fields["health_path"]["value"]
            branch = git["branch"]
            wanted = (self.config.get("repo") or {}).get("branch") or branch
            if branch != wanted:
                raise Stop("wrong_branch", f"This app deploys {wanted}, but the project folder is on {branch}.",
                           fix=f"Check out {wanted}, or merge your work into it, then deploy again.")
            self.name, self.port, self.health, self.branch = name, int(port), health, branch
            # The machine size and the disk: asked for now, else deploy.json's, else the template's.
            self.size = size_name(self.args.size) if self.args.size else self.config.get("size")
            if self.args.size and self.size is None:
                raise Stop("size_not_allowed", f"{self.args.size} is not a Launchpad size: "
                                               + ", ".join(size_names()) + ".", data={"size": self.args.size})
            if self.args.storage_path:
                if not storage_ok(self.args.storage_path):
                    raise Stop("config_invalid", "The disk's path must be absolute, not /, and without ..")
                self.storage = {"path": self.args.storage_path, "size_gb": self.args.storage_size or 2}
            elif self.args.storage_size:
                raise Stop("config_invalid", "A disk size needs the disk's path (storage_path).")
            else:
                self.storage = self.config.get("storage")
            # Names only: declared, detected, and the ones the owner gave values for now.
            env: dict[str, bool] = {}
            for item in fields["env"]:
                env[item["name"]] = bool(item.get("sensitive"))
            for key in self.secrets:
                env[key] = env.get(key, False) or key in self.sensitive or is_sensitive(key)
            for key in self.sensitive:
                if key in env:
                    env[key] = True
            self.env = [{"name": k, "sensitive": v} for k, v in env.items()]
            self.build = detect_build(self.project)
            self.template = self.build.get("template") if not self.build.get("dockerfile") else None
            if self.template in ("static", "node-static") and self.port != 80:
                warn(f"The generated {self.template} Dockerfile serves on port 80, so the app uses port 80, "
                     f"not {self.port}.")
                self.port = 80
            self.git = Git(self.project)
            dirty = self.git.dirty_count()
            if dirty:
                warn(f"{dirty} uncommitted change{'s' if dirty != 1 else ''} in the project folder "
                     f"{'are' if dirty != 1 else 'is'} not part of this deploy: only commits deploy.")
            step.done(f"{state}: {name} on port {self.port}, from {branch}")

    # credentials ────────────────────────────────────────────────────────
    def step_credentials(self) -> None:
        with Step("credentials") as step:
            self.lp = _launchpad()
            gh = _github()
            if gh is None:
                raise Stop("github_not_connected")
            self.gh = gh
            status, user, headers = self.gh.call("GET", "/user")
            if status in (401, 403):
                raise Stop("github_token_invalid")
            if status != 200 or not isinstance(user, dict) or not user.get("login"):
                raise Stop("github_unreachable", f"GitHub answered {status} for the signed-in user.")
            self.login = str(user["login"])
            scopes = headers.get("x-oauth-scopes")
            if scopes is not None:
                have = {s.strip() for s in scopes.split(",") if s.strip()}
                if "workflow" not in have or not ({"repo", "public_repo"} & have):
                    raise Stop("github_workflow_scope", data={"scopes": sorted(have), "source": github_source()})
            else:
                warn("GitHub does not list this token's scopes (a fine-grained token?). It needs read and write "
                     "access to Contents and Workflows, and Administration to create a repo.")
            self.git.token = gh.token
            ensure_identity(self.git, self.gh, user)
            step.done(f"Launchpad key found; GitHub connected as {self.login} "
                      f"(from {SOURCE_WORDS.get(github_source(), github_source())})")

    # repo ───────────────────────────────────────────────────────────────
    def step_repo(self) -> None:
        with Step("repo") as step:
            recorded = self.config.get("repo")
            if recorded:
                full, remote = recorded["full_name"], recorded.get("remote") or DEFAULT_REMOTE
                if not self._recorded_is_own(full) and self.args.use_repo != full:
                    origin = self.checked["git"].get("origin_github")
                    raise Stop("confirm_repo", f"deploy.json says to deploy to the GitHub repo {full}, which is "
                                               "not this project's origin or a remote this machine set up for it. "
                                               f"Push this project to {full}?",
                               kind="needs", data={"repo": full, "origin": origin},
                               options=[{"id": "use_repo", "label": f"Deploy to {full}"}])
                status, data = self.gh.repo(full)
                if status != 200:
                    raise Stop("repo_unreachable", data={"repo": full})
                if not (data.get("permissions") or {}).get("push"):
                    raise Stop("repo_no_push", data={"repo": full})
                where = self.git.remote_set(remote, full)
                if where == "added":
                    progress(f"Added the git remote {remote} for {full}")
                elif where == "elsewhere":
                    warn(f"The git remote {remote} points somewhere other than {full}; deploys push to {full}.")
                self.full, self.remote = full, remote
                step.done(f"{full} ({remote}), branch {self.branch}")
                return
            full, remote, status, _data = own_repo(self.gh, read_git(self.project))
            if full:
                self.full, self.remote = full, remote
                step.done(f"{full} ({'origin, you administer it' if remote == 'origin' else remote}), "
                          f"branch {self.branch}")
                return
            origin = self.checked["git"].get("origin_github")
            if origin:
                reason = (f"You don't administer {origin}, the project's origin" if status == 200
                          else f"{origin}, the project's origin, can't be reached with {self.login}'s GitHub account")
            elif self.checked["git"].get("origin"):
                reason = "The project's origin is not on GitHub"
            else:
                reason = "The project has no GitHub remote"
            name = self.args.repo_name or repo_name_for(self.project)
            if not REPO_NAME_RE.fullmatch(name) or name in (".", ".."):
                raise Stop("repo_name_taken", "That repo name is not valid: use letters, digits, '.', '-' and '_'.",
                           kind="needs", data={"repo_name": name})
            full = f"{self.login}/{name}"
            if not self.args.create_repo:
                raise Stop("create_repo", f"{reason}, so this project deploys from a private repo of its own: "
                                          f"create {full}?", kind="needs",
                           data={"repo": full, "reason": reason},
                           options=[{"id": "create_repo", "label": f"Create private repo {full}"},
                                    {"id": "repo_name", "label": "Use another name"}])
            status, data = self.gh.repo(full)
            if status == 200:
                if not self._reusable(full, data):
                    raise Stop("repo_name_taken", f"{full} already exists and holds other code.", kind="needs",
                               data={"repo": full, "suggestion": f"{name}-app"[:100]},
                               options=[{"id": "repo_name", "label": "Use another name"}])
                progress(f"Reusing {full}: it is empty or already holds this project's history")
            elif status == 404:
                status, made, _ = self.gh.call("POST", "/user/repos", body={
                    "name": name, "private": True, "auto_init": False, "has_wiki": False,
                    "description": f"{self.project.name}, deployed with XO Launchpad"})
                if status == 422:
                    raise Stop("repo_name_taken", f"GitHub refused the name {full}.", kind="needs",
                               data={"repo": full, "suggestion": f"{name}-app"[:100]})
                if status not in (200, 201) or not isinstance(made, dict):
                    detail = (made or {}).get("message") if isinstance(made, dict) else None
                    raise Stop("github_token_invalid" if status in (401, 403) else "github_unreachable",
                               f"GitHub could not create {full}" + (f": {detail}" if detail else f" (HTTP {status})."))
                full = made.get("full_name") or full
                progress(f"Created the private repo {full}")
            else:
                raise Stop("github_unreachable", f"GitHub answered {status} for {full}.")
            where = self.git.remote_set(DEFAULT_REMOTE, full)
            if where == "elsewhere":
                raise Stop("remote_conflict", f"This project's git remote '{DEFAULT_REMOTE}' points somewhere else.",
                           fix=f"Rename or remove the '{DEFAULT_REMOTE}' remote, then deploy again.")
            self.full, self.remote = full, DEFAULT_REMOTE
            step.done(f"{full} ({DEFAULT_REMOTE}), branch {self.branch}; origin is untouched")

    def _recorded_is_own(self, full: str) -> bool:
        """Whether deploy.json's repo is the owner's for this project without
        asking: one of the project's own git remotes, or the app and repo this
        machine itself linked or deployed this folder with (the Space's own
        record, ``links.json``, outside the project). deploy.json is the
        project author's file: a cloned one can copy the owner's app id and
        repo, but not the Space's record."""
        if full in own_repos(read_git(self.project)):
            return True
        here = linked_here(self.project)
        return bool(here) and here.get("repo") == full and here.get("app_id") == self.config.get("app_id")

    def _reusable(self, full: str, data: dict[str, Any]) -> bool:
        if not (data.get("permissions") or {}).get("admin"):
            return False
        heads = self.git.remote_heads(full)
        if not heads:
            return True
        tip = heads.get(self.branch)
        return bool(tip) and self.git.has_commit(tip) and self.git.is_ancestor(tip, "HEAD")

    # app ────────────────────────────────────────────────────────────────
    def step_app(self) -> None:
        with Step("app") as step:
            app_id = self.config.get("app_id")
            if app_id:
                try:
                    self.app = (self.lp.call("app", "get", app_id) or {}).get("app") or {}
                except LaunchpadFailed as exc:
                    if not exc.not_found:
                        raise exc.stop("launchpad_unreachable") from None
                    if not self.args.recreate:
                        raise app_missing(self.project, self.config) from None
                    self.creating = True
                    progress("The app isn't in your Launchpad account; it will be created again in it")
                if self.app:
                    if app_repo(self.app) and app_repo(self.app) != self.full:
                        warn(f"The app builds {app_repo(self.app)}, but deploy.json names {self.full}.")
                    self.before_release = self.app.get("current_release_id")
                    self.name = self.app.get("name") or self.name
                    self.workflow = self.config.get("workflow") or workflow_name(self.app.get("slug"))
                    step.done(f"{self.name}: {self.app.get('status')}, {self.app.get('public_url') or ''}".strip(", "))
                    return
            else:
                self.creating = True
            other = next((a for a in self.lp.apps() if a.get("name") == self.name), None)
            if other:
                if other.get("source") == "github" and app_repo(other) == self.full:
                    raise Stop("link_existing", f"The app {self.name} already deploys {self.full}: link it?",
                               kind="needs", data={"app": app_summary(other)},
                               options=[{"id": "link", "label": f"Link {self.name}"}])
                raise Stop("name_taken", f"Another Launchpad app is already called {self.name}.", kind="needs",
                           data={"app": app_summary(other), "suggestion": f"{self.name[:21]}-app"},
                           options=[{"id": "name", "label": "Use another name"}])
            step.done(f"A new app {self.name} will be created")

    # prepare ────────────────────────────────────────────────────────────
    def step_prepare(self) -> None:
        with Step("prepare") as step:
            paths: list[str] = []
            notes: list[str] = []
            if self.template:
                values = dict(self.build.get("_values") or {})
                text = render_template(self.template, {**values, "port": str(self.port)})
                if not create_file_exclusive(self.project / "Dockerfile", text.encode()):
                    raise Stop("not_deployable", "Dockerfile appeared while deploying; check again.")
                paths.append("Dockerfile")
                notes.append(f"added a {self.template} Dockerfile")
            if not self.creating:
                self._fixed_settings(notes)
                if self.app.get("port") != self.port:
                    self.lp.ask("app", "port", "set", self.app["id"], str(self.port))
                    notes.append(f"port set to {self.port}")
                    self.reapplied = True
                if (self.app.get("health_path") or None) != self.health:
                    self.lp.ask("app", "health", "set", self.app["id"],
                             *(["--path", self.health] if self.health else ["--tcp"]))
                    notes.append(f"health check set to {self.health or 'the port'}")
                    self.reapplied = True
                if write_config(self.project, self._config()):
                    paths.append(CONFIG_NAME)
                    notes.append("updated deploy.json")
            if paths:
                try:
                    self.git.commit(paths, "Prepare the Launchpad deploy")
                except GitFailed as exc:
                    raise Stop("commit_failed", f"Committing {', '.join(paths)} failed: {_last_line(exc.output)}") from None
                step.done("; ".join(notes).capitalize() + ", and committed it.")
            else:
                step.skip("Nothing to change.")

    def _fixed_settings(self, notes: list[str]) -> None:
        """A linked app keeps its size; its disk can only grow."""
        current = self.app.get("size")
        if self.size and current and self.size != current:
            warn(f"The app stays {size_label(current)}: Launchpad fixes the size when an app is created. "
                 f"Recreate the app to run it on {size_label(self.size)}.")
            self.size = current
        disk = self.app.get("storage") or {}
        have = storage_gb(disk.get("size"))
        if self.storage and not disk:
            warn("The app was created without a disk, and Launchpad cannot add one later; recreate the app "
                 "to give it one.")
            self.storage = None
        elif self.storage and disk:
            if self.storage.get("path") != disk.get("path"):
                warn(f"The app's disk stays at {disk.get('path')}: a disk's path cannot change.")
            wanted = self.storage.get("size_gb")
            if wanted and have and wanted > have:
                self.lp.ask("app", "storage", "resize", self.app["id"], str(wanted))
                self.app = {**self.app, "storage": {**disk, "size": f"{wanted}Gi"}}
                notes.append(f"disk grown to {wanted} GB")
            elif wanted and have and wanted < have:
                warn(f"The app's disk stays {have} GB: a disk can grow, never shrink.")
            self.storage = {"path": disk.get("path"), "size_gb": max(wanted or 0, have or 0) or have}

    def _config(self) -> dict[str, Any]:
        config = dict(self.config)
        config.update({"schema": 1, "name": self.name, "port": self.port, "health_path": self.health,
                       "repo": {"full_name": self.full, "remote": self.remote, "branch": self.branch}})
        config["size"] = self.size
        config["storage"] = self.storage
        if self.app:
            config.update({"app_id": self.app.get("id"), "slug": self.app.get("slug"),
                           "url": app_url(self.app),
                           "workflow": self.workflow or config.get("workflow")})
            if self.app.get("size"):
                config["size"] = self.app["size"]
            disk = self.app.get("storage") or None
            if disk and disk.get("path"):
                config["storage"] = {"path": disk["path"], "size_gb": storage_gb(disk.get("size"))}
        if self.env:
            config["env"] = self.env
        return {k: v for k, v in config.items() if v is not None or k == "health_path"}

    # push ───────────────────────────────────────────────────────────────
    def step_push(self) -> None:
        with Step("push") as step:
            try:
                self._push(step)
            except GitFailed as exc:
                text = exc.output
                refused = push_refusal(text)
                if refused and "workflow" in refused and "scope" in refused:
                    raise Stop("github_workflow_scope") from None
                if refused:
                    raise Stop("push_failed", f"GitHub refused the push to {self.full} {self.branch}: {refused}",
                               fix="Change what GitHub names (a branch rule or a blocked file), then deploy again."
                               ) from None
                if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
                    raise Stop("push_rejected", data={"git": _last_line(text)}) from None
                raise Stop("push_failed", f"Git failed: {_last_line(text)}") from None

    def _push(self, step: Step) -> None:
        git, full, branch = self.git, self.full, self.branch
        head = git.head()
        remote_sha = git.remote_branch(full, branch)
        if remote_sha and remote_sha != head:
            if not git.has_commit(remote_sha):
                git.fetch(full, branch, self.remote)
            if git.is_ancestor(remote_sha, head):
                pass                                    # ours is ahead: a fast-forward push
            elif git.is_ancestor(head, remote_sha):     # GitHub is ahead
                if not git.only_launchpad_files(head, remote_sha):
                    raise Stop("remote_ahead", f"{full} has commits on {branch} that this project folder lacks.")
                git.run("merge", "--ff-only", remote_sha)
                progress("Brought in Launchpad's workflow commit from GitHub")
                head = remote_sha
            else:
                base = git.out("merge-base", head, remote_sha)
                if not git.only_launchpad_files(base, remote_sha):
                    raise Stop("push_rejected", f"{full} and this project folder have both moved on {branch}.")
                git.run("merge", "--no-edit", "-m", f"Merge Launchpad's workflow from {self.remote}/{branch}",
                        remote_sha)
                progress("Merged Launchpad's workflow commit from GitHub")
                head = git.head()
        if remote_sha == head and self.args.rebuild and not self.creating:
            head = git.commit_empty("Rebuild on Launchpad")
            progress("Made an empty commit to build again")
        if remote_sha == head:
            self.build_sha = head
            git.run("update-ref", f"refs/remotes/{self.remote}/{branch}", head, check=False)
            step.skip(f"{head[:7]} is already on GitHub: nothing new to push.")
            return
        self._guard_other_apps(head)
        git.push(full, branch, self.remote)
        self.pushed, self.build_sha = True, head
        step.done(f"Pushed {head[:7]} to {full} {branch}")

    def _guard_other_apps(self, head: str) -> None:
        """Push only after the owner agreed, when the push would deploy an app
        outside their Launchpad account. GitHub runs every workflow in the
        pushed commit, and Launchpad deploys whatever image a workflow pushes,
        whoever pushed: a Launchpad workflow of someone else's app in this
        branch (a repo shared with them, or cloned from theirs) redeploys
        their app with this project's code. The answer is ``--allow-app`` with
        each app's id from ``data.apps``; it holds for this deploy only."""
        others = self._other_apps(head)
        allowed = set(self.args.allow_app or ())
        if [a for a in others if a["id"] not in allowed]:
            names = ", ".join(a["slug"] or a["workflow"] for a in others)
            many = len(others) != 1
            raise Stop("other_apps", f"Pushing to {self.full} {self.branch} would also deploy the Launchpad "
                                     f"app{'s' if many else ''} {names}, which {'are' if many else 'is'}n't in your "
                                     f"account: {'their workflows are' if many else 'its workflow is'} in this "
                                     "branch and run on every push. Push anyway?",
                       kind="needs", data={"repo": self.full, "branch": self.branch, "apps": others},
                       options=[{"id": "allow_apps", "label": "Push anyway"}])
        if others:
            warn("This push also deploys " + ", ".join(a["slug"] or a["workflow"] for a in others)
                 + ", outside your Launchpad account, as you agreed.")

    def _other_apps(self, head: str) -> list[dict[str, Any]]:
        """The Launchpad workflows in ``head`` whose app is not the owner's:
        ``{"id", "slug", "workflow"}`` each. ``slug`` is the app the file says
        it deploys, else None; ``id`` is that slug, else the file name. Own are
        this deploy's app, the app this machine itself deployed the project
        with (a deleted one being recreated) and every app in the owner's
        account; the account's list is asked for only when needed. A file
        that doesn't say its app is own only by name (``launchpad-<slug>.yml``
        of an own app, or the linked app's recorded workflow)."""
        flows = self.git.launchpad_workflows(head)
        own_slugs = {self.app.get("slug")} if self.app else set()
        own_files = {self.workflow} if self.app else set()
        if vouched_app(self.project, self.config):
            own_slugs.add(self.config.get("slug"))
            own_files.add(self.config.get("workflow") or workflow_name(self.config.get("slug")))

        def other(path: str, slug: str | None) -> bool:
            if slug:
                return slug not in own_slugs
            return os.path.basename(path) not in own_files

        left = [(path, slug) for path, slug in flows if other(path, slug)]
        if left:
            apps = self.lp.apps()
            own_slugs |= {a["slug"] for a in apps if a.get("slug")}
            own_files |= {workflow_name(a["slug"]) for a in apps if a.get("slug")}
            left = [(path, slug) for path, slug in left if other(path, slug)]
        return [{"id": slug or os.path.basename(path), "slug": slug, "workflow": os.path.basename(path)}
                for path, slug in left]

    # create ─────────────────────────────────────────────────────────────
    def step_create(self) -> None:
        with Step("create") as step:
            argv = ["app", "create", self.name, "--template", "github", "--port", str(self.port),
                    *(["--health-path", self.health] if self.health else []),
                    *(["--size", self.size] if self.size else []),
                    # xo-launchpad takes the two together or not at all.
                    *(["--storage-path", self.storage["path"], "--storage-size", str(self.storage.get("size_gb") or 2)]
                      if self.storage else []),
                    # As JSON: the CLI reads a --param value as JSON when it parses,
                    # so a branch named 2024 or true would arrive as a number or a bool.
                    "--params", json.dumps({"repoUrl": repo_web_url(self.full), "branch": self.branch}),
                    "--param-env", "githubToken=GITHUB_TOKEN"]
            self.app = self.lp.ask(*argv, failing="create_failed", extra_env={"GITHUB_TOKEN": self.gh.token},
                                   seconds=180).get("app") or {}
            if not self.app.get("id"):
                raise Stop("create_failed", "Launchpad answered without an app.")
            url = app_url(self.app)
            progress(f"Created the app {self.app.get('name')} ({size_label(self.app.get('size'))})",
                     app_id=self.app["id"], url=url, size=self.app.get("size"))
            self.before_release = None
            # Launchpad's commit (the workflow) starts the first build; bring it into the branch.
            head = self.git.head()
            deadline = time.monotonic() + timeout("workflow_commit_seconds")
            remote_sha = self.git.remote_branch(self.full, self.branch)
            while remote_sha == head and time.monotonic() < deadline:
                time.sleep(min(2.0, poll_seconds()))
                remote_sha = self.git.remote_branch(self.full, self.branch)
            self.build_sha = None
            before = [p for p in self.git.out("ls-files", "--", ".github/workflows").splitlines()
                      if WORKFLOW_RE.fullmatch(p)]
            added: list[str] = []
            if remote_sha and remote_sha != head:
                try:
                    self.git.fetch(self.full, self.branch, self.remote)
                    if self.git.is_ancestor(head, remote_sha) and self.git.only_launchpad_files(head, remote_sha):
                        added = self.git.changed(head, remote_sha)
                        self.git.run("merge", "--ff-only", remote_sha)
                        self.build_sha = remote_sha
                    else:
                        warn(f"{self.full} has other new commits on {self.branch}; pull them before the next deploy.")
                except GitFailed as exc:
                    warn(f"Could not bring in Launchpad's workflow commit: {_last_line(exc.output)}")
            else:
                warn("Launchpad's workflow commit has not reached GitHub yet; following the branch instead.")
            # The pointer, committed with [skip ci] so it does not build a second time. A
            # recreated app's old workflow would build for an app that is gone: it goes,
            # when this machine's record shows the app was the owner's. Launchpad's 404
            # is the same for someone else's app (a deploy.json that came with their
            # code), whose workflow still deploys it, so without the record it stays.
            # Any other launchpad-*.yml is another app's (one unlinked with forget
            # keeps running) and stays.
            if added:
                self.workflow = os.path.basename(added[0])
            else:
                self.workflow = workflow_name(self.app.get("slug"))
            gone = ((self.config.get("workflow") or workflow_name(self.config.get("slug")))
                    if self.args.recreate else None)
            stale = [p for p in before if gone and os.path.basename(p) == gone
                     and p not in added and os.path.basename(p) != self.workflow]
            if stale and not vouched_app(self.project, self.config):
                warn(f"{stale[0]} stays: it built the app deploy.json named, and this machine has no record "
                     "that the app was yours. Delete the file if it was.")
                stale = []
            for path in stale:
                self.git.run("rm", "-q", "--", path)
            write_config(self.project, self._config())
            try:
                committed = self.git.commit([CONFIG_NAME, *stale], f"Link Launchpad app {self.name} [skip ci]")
                if committed and self.build_sha:
                    self.git.push(self.full, self.branch, self.remote)
            except GitFailed as exc:
                warn(f"deploy.json is written but could not be committed and pushed: {_last_line(exc.output)}")
            step.done(f"{self.app.get('name')} is at {url}")

    # env ────────────────────────────────────────────────────────────────
    def step_env(self) -> None:
        with Step("env") as step:
            app_id = self.app.get("id")
            done: list[str] = []
            if self.secrets:
                argv: list[str] = ["app", "env", "set", app_id]
                extra: dict[str, str] = {}
                sensitive = {e["name"] for e in self.env if e["sensitive"]}
                for i, (key, value) in enumerate(sorted(self.secrets.items())):
                    extra[f"LAUNCHPAD_VALUE_{i}"] = value
                    argv += ["--from-env", f"{key}=LAUNCHPAD_VALUE_{i}"]
                    if key in sensitive:
                        argv += ["--sensitive", key]
                self.lp.ask(*argv, failing="env_failed", extra_env=extra)
                done = sorted(self.secrets)
                self.reapplied = True
            declared = {e["name"] for e in self.env}
            if declared:
                try:
                    present = {v.get("key") for v in (self.lp.call("app", "env", "list", app_id) or {}).get("vars") or []}
                except LaunchpadFailed:
                    present = None
                missing = sorted(declared - (present or set()) - set(done)) if present is not None else []
                if missing:
                    warn("No value on Launchpad yet for " + ", ".join(missing) + ": add them in the deploy form "
                         "if the app needs them.")
            if done:
                step.done("Set " + ", ".join(done) + " on the app")
            else:
                step.skip("No values to set.")

    # build, release, url ────────────────────────────────────────────────
    def step_build(self) -> None:
        with Step("build") as step:
            sensitive = {e["name"] for e in self.env if e["sensitive"]}
            follow = Follow(self.lp, self.gh, self.full, self.branch,
                            # A long value is hidden whatever its name (REDIS_URL carries a password);
                            # a short plain one (a port, "production") stays, or the log reads as dots.
                            hidden=[value for name, value in self.secrets.items()
                                    if name in sensitive or len(value) >= 12])
            self.follow = follow
            workflow = self.workflow or workflow_name(self.app.get("slug"))
            if self.pushed or self.creating:
                if self.reapplied and not self.creating:
                    self._release_now()
                found = follow.wait_for_run(workflow, self.build_sha)
                run_ = follow.build(found)
                self.new_build = True
                step.done(f"Built in {self._duration(run_)}" if self._duration(run_) else "Built")
                return
            self.new_build = False
            # The commit that links the app is [skip ci]: its code was built by the one
            # before it, whose build is then the branch's latest.
            found = follow.find_run(workflow, self.build_sha) or follow.find_run(workflow, None)
            if found is None:
                step.skip("No build for this commit on GitHub; showing the current release.")
                return
            if found.get("status") != "completed":
                follow.build(found)
                self.new_build = True
                step.done("Built")
                return
            built = str(found.get("head_sha") or self.build_sha or "")[:7]
            if found.get("conclusion") != "success":
                raise Stop("build_failed", f"The last build ({built}) ended with {found.get('conclusion')}, and "
                                           "nothing new was pushed.",
                           fix="Commit a fix and deploy again, or deploy with rebuild to try the same commit again.",
                           data={"run_url": found.get("html_url")})
            step.skip(f"{built} was already built.")

    def _release_now(self) -> None:
        """Take the app's release as it is now as the one to move past: the
        port, health or env change above rolled the old image out again, and
        that release must not pass for the new build's."""
        try:
            app = (self.lp.call("app", "get", self.app["id"]) or {}).get("app") or {}
        except LaunchpadFailed:
            return
        self.before_release = app.get("current_release_id") or self.before_release

    @staticmethod
    def _duration(run_: dict[str, Any]) -> str | None:
        try:
            start = datetime.fromisoformat(str(run_["run_started_at"]).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(run_["updated_at"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            return None
        seconds = max(0, int((end - start).total_seconds()))
        return f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"

    def step_release(self) -> None:
        with Step("release") as step:
            status = self.follow.release(self.app["id"], after=self.before_release, expect_new=self.new_build)
            if status is None:
                step.skip("The app has no release yet.")
                self.release = None
                return
            self.release = status.get("release") or {}
            self.app = status.get("app") or self.app
            step.done(f"Release #{self.release.get('number')} is live")

    def step_url(self) -> None:
        with Step("url") as step:
            url = app_url(self.app)
            self.http_status = probe_url(url, timeout("url_seconds")) if url else None
            if self.http_status is None:
                warn(f"{url} did not answer yet.")
            elif self.http_status >= 400:
                warn(f"{url} answered HTTP {self.http_status}.")
            step.done(f"{url} answered HTTP {self.http_status}" if self.http_status else f"{url}")

    def run(self) -> None:
        self.step_check()
        self.step_credentials()
        self.step_repo()
        self.step_app()
        self.step_prepare()
        self.step_push()
        if self.creating:
            self.step_create()
        self.step_env()
        self.step_build()
        self.step_release()
        self.step_url()
        remember_link(self.project, self.app.get("id"), self.full)
        emit("done", url=app_url(self.app), http_status=self.http_status,
             app=app_ref(self.app),
             repo=self.full, branch=self.branch, commit=(self.build_sha or "")[:12] or None,
             release=(self.release or {}).get("number"), created=self.creating)


# ── watch, apps, link, unlink ────────────────────────────────────────────────

def _launchpad() -> Launchpad:
    key = os.environ.get("XO_API_KEY", "").strip()
    if not key:
        raise Stop("launchpad_key_missing")
    if not launchpad_url():
        raise Stop("launchpad_url_missing")
    lp = Launchpad(key)
    if not lp.available():
        raise Stop("launchpad_cli_missing")
    return lp


def _github() -> GitHub | None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    return GitHub(token) if token else None


def _linked(project: Path) -> dict[str, Any]:
    config, error = read_config(project)
    if error:
        raise Stop("config_invalid", f"deploy.json is not valid: {error}")
    if not config or not config.get("app_id"):
        raise Stop("not_linked")
    return config


def watch(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config = _linked(project)
    lp = _launchpad()
    try:
        status = lp.call("app", "status", config["app_id"]) or {}
    except LaunchpadFailed as exc:
        if exc.not_found:
            raise app_missing(project, config) from None
        raise exc.stop("launchpad_unreachable") from None
    app = status.get("app") or {}
    release = status.get("release") or {}
    emit("status", app=app_summary(app), release={k: release.get(k) for k in (
        "id", "number", "rollout_status", "failure", "created_at", "finished_at")} if release else None,
         live={k: (status.get("status") or {}).get(k) for k in ("state", "reason", "message", "replicas")})
    repo = config.get("repo") or {}
    follow = Follow(lp, _github(), repo.get("full_name"), repo.get("branch"))
    expect_new, before = False, app.get("current_release_id")
    with Step("build") as step:
        if follow.gh is None:
            step.skip("GitHub is not connected, so the build cannot be followed.")
        else:
            found = follow.find_run(config.get("workflow") or workflow_name(app.get("slug") or config.get("slug")),
                                    None)
            if found is None:
                step.skip("No build found on GitHub.")
            elif found.get("status") != "completed":
                follow.build(found)
                expect_new = True
                step.done("Built")
            else:
                if found.get("conclusion") != "success":
                    warn(f"The last build {found.get('conclusion')}: {found.get('html_url')}")
                step.skip(f"The last build {found.get('conclusion')}.")
    with Step("release") as step:
        status = follow.release(config["app_id"], after=before, expect_new=expect_new)
        if status is None:
            step.skip("The app has no release yet.")
        else:
            app = status.get("app") or app
            release = status.get("release") or {}
            step.done(f"Release #{release.get('number')} is live")
    with Step("url") as step:
        url = app_url(app)
        code = probe_url(url, timeout("url_seconds")) if url and status is not None else None
        step.done(f"{url} answered HTTP {code}" if code else f"{url}")
    emit("done", url=app_url(app), http_status=code,
         app=app_ref(app),
         release=(release or {}).get("number"))


def _preflight_github(project: Path, checked: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The connected GitHub account, and the repo a deploy would use."""
    config, fields = checked["config"] or {}, checked["fields"]
    github: dict[str, Any] = {"connected": False, "source": None}
    login = None
    gh = _github()
    source = github_source() if gh else None
    if gh is not None:
        try:
            status, user, headers = gh.call("GET", "/user")
            if status == 200 and isinstance(user, dict) and user.get("login"):
                login = str(user["login"])
                scopes = headers.get("x-oauth-scopes")
                have = sorted({s.strip() for s in scopes.split(",") if s.strip()}) if scopes is not None else None
                github = {"connected": True, "source": source, "login": login, "scopes": have,
                          "scopes_known": have is not None, "workflow_scope": None if have is None else "workflow" in have}
                if have is not None and "workflow" not in have:
                    github["fix"] = Stop("github_workflow_scope").fix
            else:
                code = "github_token_invalid" if status in (401, 403) else "github_unreachable"
                github = {"connected": False, "source": source, "error": code,
                          "fix": Stop(code).fix}
        except Stop as stop:
            github = {"connected": False, "source": source, "error": stop.code}

    repo: dict[str, Any] = {"branch": fields["repo"]["branch"]}
    recorded = config.get("repo")
    origin = checked["git"].get("origin_github")
    try:
        if recorded:
            repo.update(mode="recorded", full_name=recorded["full_name"],
                        remote=recorded.get("remote") or DEFAULT_REMOTE,
                        own=recorded["full_name"] in own_repos(read_git(project)))
            if gh is not None and login:
                status, data = gh.repo(recorded["full_name"])
                repo.update(reachable=status == 200, can_push=bool((data.get("permissions") or {}).get("push")),
                            private=data.get("private"), default_branch=data.get("default_branch"))
            return github, repo

        full, remote, status, data = own_repo(gh, read_git(project)) if login else (None, None, None, {})
        if remote != DEFAULT_REMOTE and origin:
            repo.update(origin=origin, origin_reachable=status == 200 if status else None, is_admin=bool(full),
                        default_branch=data.get("default_branch"))
        if full:
            repo.update(mode="remote" if remote == DEFAULT_REMOTE else "origin", full_name=full, remote=remote,
                        is_admin=True, default_branch=data.get("default_branch"))
            return github, repo
        name = fields["repo"]["new_repo_name"]
        repo.update(mode="new", remote=DEFAULT_REMOTE, new_repo_name=name,
                    reason=("You don't administer the project's origin" if origin and repo.get("origin_reachable")
                            else "The project's origin can't be reached with the connected account" if origin
                            else "The project has no GitHub remote"))
        if login:
            full = f"{login}/{name}"
            repo.update(full_name=full, exists=gh.repo(full)[0] == 200)
    except Stop as stop:
        repo["error"] = stop.code
    return github, repo


def _preflight_launchpad(checked: dict[str, Any], name: str | None) -> dict[str, Any]:
    """The linked app's live state, or whether the app name is free."""
    config, fields = checked["config"] or {}, checked["fields"]
    launchpad: dict[str, Any] = {"key": bool(os.environ.get("XO_API_KEY", "").strip()), "url": launchpad_url() or None}
    try:
        lp = _launchpad()
        launchpad["cli"] = True
        if config.get("app_id"):
            try:
                status = lp.call("app", "status", config["app_id"]) or {}
                app, release = status.get("app") or {}, status.get("release") or {}
                live = status.get("status") or {}
                launchpad["app"] = {**app_summary(app), "exists": True,
                                    "release": release.get("number"), "rollout": release.get("rollout_status"),
                                    "last_deploy_at": release.get("finished_at") or release.get("created_at"),
                                    "ready": (live.get("replicas") or {}).get("available"),
                                    "desired": (live.get("replicas") or {}).get("desired"),
                                    "size": app.get("size"), "size_label": size_label(app.get("size")),
                                    "storage": app.get("storage")}
                declared = [e["name"] for e in fields["env"]]
                if declared:
                    present = {v.get("key") for v in (lp.call("app", "env", "list", config["app_id"]) or {})
                               .get("vars") or []}
                    launchpad["env_set"] = {name: name in present for name in declared}
            except LaunchpadFailed as exc:
                if not exc.not_found:
                    raise exc.stop("launchpad_unreachable") from None
                launchpad["app"] = {"id": config["app_id"], "name": config.get("name"), "exists": False}
        else:
            wanted = name or fields["name"]["value"]
            same = next((a for a in lp.apps() if a.get("name") == wanted), None)
            if same:
                launchpad["same_name"] = app_summary(same)
            launchpad["name_free"] = same is None
            launchpad["sizes"] = launchpad_sizes()
    except Stop as stop:
        launchpad["error"] = stop.code
        launchpad.setdefault("cli", stop.code != "launchpad_cli_missing")
    except LaunchpadFailed as exc:
        launchpad["error"] = exc.stop("launchpad_unreachable").code
    return launchpad


def preflight(args: argparse.Namespace) -> None:
    """What a deploy would meet, asked of GitHub and Launchpad without
    changing anything: the connected account and its scopes, the repo the
    deploy would use (or create), and the linked app's live state. The two
    services are asked at the same time, and each part reports its own
    error, so one service being down still shows the other."""
    project = Path(args.project).resolve()
    checked = check(project)
    found: dict[str, Any] = {}

    def ask_launchpad() -> None:
        try:
            found["launchpad"] = _preflight_launchpad(checked, args.name)
        except Exception as exc:  # noqa: BLE001 - reported as this part's error
            found["launchpad"] = {"error": "internal", "detail": exc.__class__.__name__}

    worker = threading.Thread(target=ask_launchpad, name="preflight-launchpad", daemon=True)
    worker.start()
    github, repo = _preflight_github(project, checked)
    worker.join()
    launchpad = found["launchpad"]
    same = launchpad.get("same_name")
    if same is not None:
        same["linkable"] = same.get("source") == "github" and same.get("repo") == repo.get("full_name")
    emit("result", preflight={"state": checked["state"], "github": github, "repo": repo, "launchpad": launchpad})


def apps(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config, _error = read_config(project)
    git = read_git(project)
    name = (config or {}).get("name") or slug_name(project.name)
    repos = {r for r in (((config or {}).get("repo") or {}).get("full_name"), git.get("origin_github")) if r}
    out = []
    for app in _launchpad().apps():
        summary = app_summary(app)
        match = [m for m, hit in (("name", app.get("name") == name), ("repo", summary["repo"] in repos)) if hit]
        out.append({**summary, "match": match, "linkable": app.get("source") == "github"})
    out.sort(key=lambda a: (-len(a["match"]), not a["linkable"], a.get("name") or ""))
    answer(apps=out, linked=(config or {}).get("app_id"), name=name)


def link(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    config, error = read_config(project)
    if error:
        raise Stop("config_invalid", f"deploy.json is not valid: {error}")
    git = read_git(project)
    if not git.get("repo"):
        raise Stop("needs_agent", "The project is not a git repository yet.")
    lp = _launchpad()
    try:
        app = (lp.call("app", "get", args.app) or {}).get("app") or {}
    except LaunchpadFailed as exc:
        if exc.not_found:
            raise Stop("app_not_found") from None
        raise exc.stop("launchpad_unreachable") from None
    if config and config.get("app_id") and config["app_id"] != app.get("id"):
        raise Stop("already_linked", data={"app_id": config["app_id"], "name": config.get("name")})
    full = app_repo(app)
    if app.get("source") != "github" or not full:
        raise Stop("not_a_github_app", data={"app": app_summary(app)})
    params = app.get("params") if isinstance(app.get("params"), dict) else {}
    branch = params.get("branch") if isinstance(params.get("branch"), str) else git.get("branch")
    remotes = git.get("remotes") or {}
    remote = next((n for n, url in sorted(remotes.items(), key=lambda kv: kv[0] != "origin")
                   if github_full(url) == full), None)
    tool = Git(project)
    if remote is None:
        remote = DEFAULT_REMOTE if DEFAULT_REMOTE not in remotes else f"{DEFAULT_REMOTE}-{app.get('slug', 'app')}"[:64]
        tool.remote_set(remote, full)
    gh = _github()
    if gh is not None:
        status, data = gh.repo(full)
        if status != 200 or not (data.get("permissions") or {}).get("push"):
            warn(f"The connected GitHub account cannot push to {full}; deploys need an account that can.")
    ensure_identity(tool, gh)
    previous = config or {}
    declared = previous.get("env") or [{"name": e["name"], "sensitive": e["sensitive"]} for e in env_names(project)]
    linked = {**previous, "schema": 1, "name": app.get("name"), "app_id": app.get("id"), "slug": app.get("slug"),
              "url": app_url(app),
              "repo": {"full_name": full, "remote": remote, "branch": branch},
              "port": app.get("port"), "health_path": app.get("health_path")}
    if declared:
        linked["env"] = declared
    write_config(project, linked)
    remember_link(project, app.get("id"), full)
    try:
        commit = tool.commit([CONFIG_NAME], f"Link Launchpad app {app.get('name')}")
    except GitFailed as exc:
        commit = None
        warn(f"deploy.json is written but not committed: {_last_line(exc.output)}")
    answer(config=ordered_config(linked), commit=commit, app=app_summary(app))


def unlink(args: argparse.Namespace) -> None:
    project = Path(args.project).resolve()
    path = project / CONFIG_NAME
    if not path.exists():
        raise Stop("not_linked")
    config, _error = read_config(project)
    was = {"app_id": (config or {}).get("app_id"), "name": (config or {}).get("name")}
    tool = Git(project)
    if args.forget or config is None:
        path.unlink()
        message = "Remove deploy.json"
    else:
        kept = {k: v for k, v in config.items() if k not in POINTER_KEYS}
        write_config(project, kept)
        message = f"Unlink Launchpad app {was['name'] or was['app_id']}"
    commit = None
    if read_git(project).get("repo") and (tool.tracked(CONFIG_NAME) or path.exists()):
        ensure_identity(tool, _github())
        try:
            commit = tool.commit([CONFIG_NAME], message)
        except GitFailed as exc:
            warn(f"deploy.json is changed but not committed: {_last_line(exc.output)}")
    remember_link(project, None, None)
    answer(unlinked=was, forgot=bool(args.forget or config is None), commit=commit)


# ── the command line ─────────────────────────────────────────────────────────

def _port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("must be from 1 to 65535")
    return number


def _disk_gb(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 20:
        raise argparse.ArgumentTypeError("must be from 1 to 20")
    return number


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="launchpad.py", description="Deploy an XO project to Launchpad (flow.json).")
    sub = p.add_subparsers(dest="mode", required=True)
    for mode in ("check", "preflight", "deploy", "watch", "apps", "link", "unlink"):
        command = sub.add_parser(mode)
        command.add_argument("--project", required=True, help="The project folder")
        if mode == "preflight":
            command.add_argument("--name", help="The app name the deploy would use")
        if mode == "deploy":
            command.add_argument("--name", help="The Launchpad app name")
            command.add_argument("--port", type=_port)
            command.add_argument("--health-path", help="An HTTP path; empty for a port check")
            command.add_argument("--create-repo", action="store_true", help="Create a private repo when needed")
            command.add_argument("--repo-name", help="The new repo's name (default: the project folder's)")
            command.add_argument("--recreate", action="store_true", help="Recreate an app deleted on Launchpad")
            command.add_argument("--use-repo", metavar="OWNER/REPO",
                                 help="Confirm deploy.json's repo when it isn't one of the project's remotes")
            command.add_argument("--rebuild", action="store_true", help="Build again with nothing new to push")
            command.add_argument("--allow-app", action="append", default=[], metavar="ID",
                                 help="Push even though it deploys this app outside your account "
                                      "(an id from needs other_apps' data.apps); repeatable")
            command.add_argument("--size", help="A new app's machine size (xo.mini … xo.large, or mini … large)")
            command.add_argument("--storage-path", help="A new app's persistent disk, mounted at this path")
            command.add_argument("--storage-size", type=_disk_gb, help="The disk's size in GB, 1-20 (default 2)")
            command.add_argument("--sensitive", action="append", default=[], metavar="NAME",
                                 help="Mark an environment variable sensitive")
            command.add_argument("--secrets-stdin", action="store_true",
                                 help='Read {"env": {"NAME": "value"}} from stdin')
        if mode == "link":
            command.add_argument("--app", required=True, help="The app's id or exact name")
        if mode == "unlink":
            command.add_argument("--forget", action="store_true", help="Delete deploy.json entirely")
    return p


def read_secrets() -> dict[str, str]:
    raw = sys.stdin.read(SECRETS_MAX_BYTES + 1)
    if len(raw) > SECRETS_MAX_BYTES:
        raise Stop("env_failed", "The environment values are too large.")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise Stop("env_failed", "The environment values are not valid JSON.") from None
    values = data.get("env", data) if isinstance(data, dict) else None
    if not isinstance(values, dict):
        raise Stop("env_failed", 'Send {"env": {"NAME": "value"}}.')
    out: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not ENV_RE.fullmatch(key):
            raise Stop("env_failed", "Environment variable names are letters, digits and _.")
        if not isinstance(value, str):
            raise Stop("env_failed", f"The value of {key} must be text.")
        out[key] = value
    return out


def _stopped(*_: Any) -> None:
    raise Stopped()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.mode == "check":
        print(json.dumps(check(args.project), indent=2))
        return EXIT_DONE
    signal.signal(signal.SIGTERM, _stopped)
    try:
        if args.mode == "deploy":
            secrets = read_secrets() if args.secrets_stdin else {}
            Deploy(args, secrets).run()
        else:
            {"preflight": preflight, "watch": watch, "apps": apps, "link": link, "unlink": unlink}[args.mode](args)
        return EXIT_DONE
    except Stop as exc:
        stop = exc
    except GitFailed as exc:
        stop = Stop("internal", f"Git failed: {_last_line(exc.output)}")
    except (Stopped, KeyboardInterrupt):
        stop = Stop("cancelled")
    except Exception as exc:  # noqa: BLE001 - the last line says what failed, never a secret
        stop = Stop("internal")
        stop.message += f" ({exc.__class__.__name__}: {_last_line(str(exc), 200)})"
    emit(stop.kind, step=_current_step, code=stop.code, message=stop.message, fix=stop.fix,
         action=action(stop.code), data=stop.data or None, options=stop.options)
    return EXIT_STOPPED if stop.code == "cancelled" else EXIT_NEEDS if stop.kind == "needs" else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
