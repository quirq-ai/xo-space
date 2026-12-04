"""XO's own git commands, through the one executor (``utils.commands.run``),
and the parsers for what they print. Storm's worktrees and integrity check,
and Space's project files (history, changes), all run git through here; the
old ``storm/worktrees/git`` import path still resolves to this module.

Every command runs with the project's (or the tree's) parent as git's
ceiling, so a broken ``.git`` never makes git act on a repository above the
project, with hooks and fsmonitor off, and with no transport allowed: a
hook, an fsmonitor command, or a partial clone's transport
(``core.sshCommand``, ``remote.<r>.uploadpack``, run to fetch a missing
object) is code an agent may have written into the repository's config, and
XO's own git calls must never run it. ``GIT_NO_LAZY_FETCH`` (git 2.44) stops
the fetch before it starts; an older git ignores it, so
``GIT_ALLOW_PROTOCOL`` set to no protocol (git 2.6) refuses every
transport too, whatever the repository's ``protocol.<name>.allow`` says (the
environment wins over config; ``-c protocol.allow=never`` would not). None of
XO's own git commands needs a transport, except :func:`ls_remote_heads`
and :func:`files_differ_from`: they read a public repository over https,
with no repository, user or system config at all.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from services.errors import ServiceError
from utils.commands import CommandResult, run, run_sync, streaming

#: A local git command that takes longer than this has hung (a lock held by
#: a crashed git, a stuck filesystem).
GIT_TIMEOUT_S = 60.0
#: ``git worktree add --relative-paths`` exists from this version on.
RELATIVE_PATHS_SINCE = (2, 48)
#: ``--attr-source`` (what a project's changes are read with) exists from this version on.
ATTR_SOURCE_SINCE = (2, 40)
_SAFE = ("--no-optional-locks", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
#: The environment every XO git command runs with (beside its ceiling).
_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}

_version: tuple[int, int] | None = None


class GitFailed(ServiceError):
    """A git command failed where nothing the person did explains it: worth
    retrying (the engine backs off and starts again)."""

    def __init__(self, what: str, result: CommandResult) -> None:
        why = (result.stderr or result.output).strip().splitlines()
        super().__init__("git_failed", f"git couldn't {what}: {why[-1] if why else 'no output'}. If this "
                                       "repeats, run that git command in the project to see why.", status=500)
        self.result = result


def _env(cwd: Path, extra: Mapping[str, str] | None) -> dict[str, str]:
    return {**os.environ, **_ENV, "GIT_CEILING_DIRECTORIES": str(Path(cwd).parent), **(extra or {})}


async def git(cwd: Path, *args: str, env: Mapping[str, str] | None = None, input: bytes | None = None,
              timeout: float = GIT_TIMEOUT_S, log_output: bool = True) -> CommandResult:
    """Run ``git <args>`` in ``cwd``; the caller reads the result. ``env``
    adds variables (an index or object folder of the caller's own); the safe
    options come first on the command line, so it can't lift them.
    ``log_output`` False keeps a file's content (a diff, a version) out of
    the command log."""
    return await run(["git", *_SAFE, *args], cwd=cwd, timeout=timeout, env=_env(cwd, env), input=input,
                     separate_stderr=True, log_output=log_output)


def git_sync(cwd: Path, *args: str, timeout: float = GIT_TIMEOUT_S, log_output: bool = True,
             ceiling: Path | None = None, env: Mapping[str, str] | None = None) -> CommandResult:
    """``git`` for synchronous callers (a route that runs in the threadpool).
    ``ceiling`` replaces ``cwd``'s parent as the folder git never looks in or
    above: a caller in a project's sub-folder passes the project's parent, so
    git still finds the project's own repository. ``env`` adds variables (a
    ``GIT_DIR`` of the caller's choosing), as for :func:`git`."""
    extra = {**({"GIT_CEILING_DIRECTORIES": str(ceiling)} if ceiling is not None else {}), **(env or {})} or None
    return run_sync(["git", *_SAFE, *args], cwd=cwd, timeout=timeout, env=_env(cwd, extra),
                    separate_stderr=True, log_output=log_output)


def git_streaming(cwd: Path, *args: str, env: Mapping[str, str] | None = None, input: bytes | None = None):
    """Stream ``git <args>`` with :func:`git`'s safe options; never logged, since output is project content."""
    return streaming(["git", *_SAFE, *args], cwd=cwd, env=_env(cwd, env), input=input)


async def git_bytes(cwd: Path, *args: str, env: Mapping[str, str] | None = None,
                    timeout: float = GIT_TIMEOUT_S) -> tuple[int, bytes]:
    """``git <args>``'s exit code and exact stdout bytes; ``(-1, b"")`` when git can't run or times out."""
    try:
        async with git_streaming(cwd, *args, env=env) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            # stderr is read alongside: a git that writes much of it must not
            # block on a full pipe while stdout is awaited.
            out, _ = await asyncio.wait_for(asyncio.gather(proc.stdout.read(), proc.stderr.read()),
                                            timeout=timeout)
            code = await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (OSError, asyncio.TimeoutError):
        return -1, b""
    return code, out


async def git_out(cwd: Path, what: str, *args: str) -> str:
    """``git <args>``'s output; ``GitFailed`` (saying it couldn't ``what``)
    when it fails."""
    result = await git(cwd, *args)
    if not result.ok:
        raise GitFailed(what, result)
    return result.output


async def version() -> tuple[int, int]:
    """git's (major, minor), read once per server."""
    global _version
    if _version is None:
        out = await git_out(Path.cwd(), "report its version", "version")
        # "git version 2.39.5 (Apple Git-154)": the number is not always last.
        match = re.search(r"\bversion (\d+)\.(\d+)", out)
        _version = (int(match[1]), int(match[2])) if match else (0, 0)
    return _version


async def relative_paths() -> bool:
    """Whether this git records a worktree's paths relative to each other,
    so the worktree survives a rename of the project folder (R-G §2)."""
    return await version() >= RELATIVE_PATHS_SINCE


async def default_branch(folder: Path) -> str | None:
    """The ref that holds the repository's default branch: ``origin/HEAD``'s
    branch, else ``main``, else ``master`` (each as a local branch, else its
    remote-tracking copy), else what the main checkout has checked out.
    None when none of them exists (an empty repository). Read only."""
    result = await git(folder, "for-each-ref", "--format=%(refname)\t%(symref)", "refs/remotes/origin/HEAD",
                       "refs/heads/main", "refs/heads/master", "refs/remotes/origin/main", "refs/remotes/origin/master")
    refs = dict(line.split("\t", 1) for line in result.output.splitlines() if "\t" in line) if result.ok else {}
    names = []
    origin_head = refs.get("refs/remotes/origin/HEAD") or ""
    if origin_head.startswith("refs/remotes/origin/"):
        names.append(origin_head.removeprefix("refs/remotes/origin/"))
    names += ["main", "master"]
    for name in names:
        for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}"):
            if ref in refs or (await git(folder, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")).ok:
                return ref
    common = await git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.ok:
        head = await git(Path(common.output.strip()).parent, "symbolic-ref", "--quiet", "HEAD")
        if head.ok and head.output.strip():
            return head.output.strip()
    return None


#: Reading a remote's branches over the network takes longer than this only when it hangs.
LS_REMOTE_TIMEOUT_S = 30.0


def parse_heads(output: str) -> dict[str, str]:
    """``git ls-remote --heads`` output as ``{branch: commit}``."""
    heads = {}
    for line in output.splitlines():
        commit, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = commit
    return heads


async def ls_remote_heads(url: str, timeout: float = LS_REMOTE_TIMEOUT_S) -> dict[str, str]:
    """A remote repository's branches and their commits. ``url`` must be
    https (ValueError otherwise); git runs outside any repository (in ``/``)
    with no user or system config, so no ``insteadOf``, credential helper or
    proxy setting can redirect it. ``GitFailed`` when the remote can't be
    read (no network, no such repository)."""
    if not url.startswith("https://"):
        raise ValueError(f"only https remotes are read, not {url!r}")
    env = {**os.environ, **_ENV, "GIT_ALLOW_PROTOCOL": "https", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": "/"}
    result = await run(["git", *_SAFE, "ls-remote", "--heads", "--", url], cwd="/", timeout=timeout, env=env,
                       separate_stderr=True)
    if not result.ok:
        raise GitFailed(f"read the branches of {url}", result)
    return parse_heads(result.output)


async def files_differ_from(url: str, branch: str, folder: Path,
                            timeout: float = LS_REMOTE_TIMEOUT_S) -> tuple[str, list[str]]:
    """The head commit of ``branch`` at the https remote ``url``, and the
    files that commit tracks which ``folder`` doesn't hold exactly (content
    or mode differs, or missing): none when ``folder`` holds that commit.
    Files it doesn't track (a venv, build output) don't count. Only the
    commit's trees are fetched, no file contents, into a throwaway
    repository, with :func:`ls_remote_heads`' hardening; ``folder`` is only
    read. ``GitFailed`` when the branch can't be fetched or compared."""
    if not url.startswith("https://"):
        raise ValueError(f"only https remotes are read, not {url!r}")
    with tempfile.TemporaryDirectory(prefix="xo-compare-") as tmp:
        repo = Path(tmp) / "repo.git"
        steps = (("create a scratch repository", ("init", "-q", "--bare", str(repo))),
                 (f"fetch {branch} of {url}",
                  ("--git-dir", str(repo), "fetch", "-q", "--depth=1", "--filter=blob:none", "--no-tags",
                   "--", url, f"refs/heads/{branch}")),
                 ("read the fetched commit", ("--git-dir", str(repo), "rev-parse", "FETCH_HEAD")))
        for what, args in steps:
            result = await _isolated(tmp, args, timeout, {"GIT_ALLOW_PROTOCOL": "https"})
            if not result.ok:
                raise GitFailed(what, result)
        commit = result.output.strip()
        return commit, await differences(repo, commit, folder, Path(tmp) / "index", timeout)


async def differences(repo: Path, commit: str, folder: Path, index: Path,
                      timeout: float = GIT_TIMEOUT_S) -> list[str]:
    """The files ``commit`` (in ``repo``, which needs only its trees) tracks
    that ``folder`` doesn't hold exactly; ``index`` is a scratch file."""
    cwd = str(index.parent)
    extra = {"GIT_DIR": str(repo), "GIT_WORK_TREE": str(folder), "GIT_INDEX_FILE": str(index)}
    read = await _isolated(cwd, ("read-tree", commit), timeout, extra)
    if not read.ok:
        raise GitFailed("list the commit's files", read)
    # Hashes the files whose stat data the fresh index lacks. Its exit code
    # only says some needed it; diff-files gives the answer.
    await _isolated(cwd, ("update-index", "-q", "--refresh"), timeout, extra)
    changed = await _isolated(cwd, ("diff-files", "--name-only", "-z"), timeout, extra)
    if not changed.ok:
        raise GitFailed("compare the files with the commit", changed)
    return [name for name in changed.output.split("\0") if name]


async def _isolated(cwd: str, args: tuple[str, ...], timeout: float, extra: Mapping[str, str]) -> CommandResult:
    """git with no user or system config (an autocrlf or filter there would
    change what a file's content is compared as)."""
    env = {**os.environ, **_ENV, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CEILING_DIRECTORIES": cwd, **extra}
    return await run(["git", *_SAFE, *args], cwd=cwd, timeout=timeout, env=env, separate_stderr=True,
                     log_output=False)


@dataclass(frozen=True)
class Entry:
    """One worktree in ``git worktree list --porcelain``."""

    path: str
    branch: str | None = None           # without refs/heads/; None when detached
    locked: str | None = None           # the lock's reason ("" when locked without one)
    prunable: bool = False              # its folder is gone


def worktree_list(output: str) -> list[Entry]:
    """``git worktree list --porcelain -z``: records of NUL-ended
    ``key value`` fields, separated by an empty field. The main worktree is
    first."""
    entries: list[Entry] = []
    fields: dict[str, str] = {}
    for item in output.split("\0"):
        if item:
            key, _, value = item.partition(" ")
            fields[key] = value
            continue
        if "worktree" in fields:
            branch = fields.get("branch")
            entries.append(Entry(fields["worktree"], branch.removeprefix("refs/heads/") if branch else None,
                                 fields.get("locked"), "prunable" in fields))
        fields = {}
    return entries


@dataclass(frozen=True)
class Change:
    """One line of ``git status --porcelain``: ``code`` is ``??`` for an
    untracked file, ``!!`` for an ignored one, else the index and worktree
    states."""

    code: str
    path: str


def status(output: str) -> list[Change]:
    """``git status --porcelain=v1 -z``. A rename or copy carries its old
    path as the next field, which is skipped."""
    changes: list[Change] = []
    fields = iter(output.split("\0"))
    for item in fields:
        if len(item) < 4:
            continue
        code, path = item[:2], item[3:]
        changes.append(Change(code, path))
        if "R" in code or "C" in code:
            next(fields, None)
    return changes
