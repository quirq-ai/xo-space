"""Skills installed from a GitHub repo: preview, then install.

* ``preview(repo, ref)`` shallow-clones a github.com repo (``services.git_clone``:
  no hooks, no submodules, no LFS, no prompt; the Space's GitHub credential
  when one is connected) into ``~/.quirq/skills/previews/<id>/`` and lists
  its skills (``SKILL.md`` up to three folders deep), pinned to the commit.
* ``install(preview_id, names, project, replace)`` copies the chosen folders,
  from that same clone, into the one canonical place (the project's
  ``.agents/skills`` or ``~/.agents/skills``), links them into every
  installed runtime and records where they came from in
  ``~/.quirq/skills/sources.json``.

Nothing from the repo runs: no install script, no ``npx``. A preview lasts
15 minutes; older ones are removed by the next preview or install, so
nothing runs in the background.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets as token_source
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from services import git_clone
from services.cowork_agent import skill_installer, skill_inventory
from services.errors import ServiceError
from services.git_safe import git
from services.storage.atomic_write import write_text_durable
from services.storage.layout import skills_dir

PREVIEW_TTL_S = 15 * 60
MAX_REPO_BYTES = 50 * 1024 * 1024
#: A preview's clone may take this long in all (git's own idle limit stops a stalled one sooner).
CLONE_TOTAL_S = 300.0
MAX_DEPTH = 3
MAX_SKILLS = 200
SCRIPT_SUFFIXES = (".sh", ".bash", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".ps1")
_META = "preview.json"
_ID = re.compile(r"^[0-9a-f]{16}$")
_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_NAME = r"[A-Za-z0-9._-]{1,100}"
_SHORT = re.compile(rf"^({_OWNER})/({_NAME})$")
_URL = re.compile(rf"^https://github\.com/({_OWNER})/({_NAME}?)(?:\.git)?(?:/tree/([^?#]+?))?/?$")
_REF = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")

#: One preview or install at a time: clones can't pile up on the disk, and
#: the sweep never removes a preview an install is copying from.
_lock = asyncio.Lock()


class SkillSourceRefused(ServiceError):
    pass


def _refused(code: str, message: str, status: int = 400) -> SkillSourceRefused:
    return SkillSourceRefused(code, message, status=status)


def parse_repo(repo: str, ref: str | None = None) -> tuple[str, str | None, str | None]:
    """``(owner/name, ref, folder in the repo)``; only github.com."""
    text = (repo or "").strip()
    folder = None
    match = _SHORT.match(text)
    if match:
        owner, name = match.groups()
    else:
        match = _URL.match(text)
        if not match:
            raise _refused("invalid_repo", "Give a GitHub repository as owner/name or https://github.com/owner/name.")
        owner, name, tree = match.groups()
        if tree:
            head, _, rest = tree.partition("/")
            ref = ref or head
            folder = rest.strip("/") or None
    name = name[:-4] if name.endswith(".git") else name
    if not name or name in (".", ".."):
        raise _refused("invalid_repo", "Give a GitHub repository as owner/name or https://github.com/owner/name.")
    if ref is not None and (not _REF.match(ref) or ref.startswith(("-", "/")) or ".." in ref):
        raise _refused("invalid_repo", "That branch or tag name can't be used.")
    if folder is not None and (".." in folder.split("/") or not _REF.match(folder)):
        raise _refused("invalid_repo", "That folder in the repository can't be used.")
    return f"{owner}/{name}", ref, folder


def previews_dir() -> Path:
    return skills_dir() / "previews"


def _sweep(now: float) -> None:
    """Remove previews older than their 15 minutes."""
    root = previews_dir()
    for entry in root.iterdir() if root.is_dir() else ():
        try:
            if now - entry.lstat().st_mtime > PREVIEW_TTL_S:
                shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
        except OSError:
            pass


def _tree_bytes(root: Path) -> int:
    total = 0
    for current, _dirs, names in os.walk(root):
        for name in names:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                pass
    return total


def _plain_file(path: str) -> bool:
    """A regular file, not a link (to a server file, or a FIFO that would block the read)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def find_skills(base: Path) -> list[Path]:
    """Folders holding a ``SKILL.md`` that is a plain file, up to
    ``MAX_DEPTH`` folders below ``base`` (``base`` itself included), never
    inside ``.git`` or through a link."""
    found = []
    for current, dirs, names in os.walk(base):
        depth = len(Path(current).relative_to(base).parts)
        dirs[:] = sorted(d for d in dirs if d != ".git" and not os.path.islink(os.path.join(current, d)))
        if depth >= MAX_DEPTH:
            dirs[:] = []
        if (skill_inventory.SKILL_FILE in names and len(found) < MAX_SKILLS
                and _plain_file(os.path.join(current, skill_inventory.SKILL_FILE))):
            found.append(Path(current))
    return found


def _has_scripts(folder: Path) -> bool:
    for current, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            path = os.path.join(current, name)
            if name.endswith(SCRIPT_SUFFIXES) or (not os.path.islink(path) and os.access(path, os.X_OK)):
                return True
    return False


def _describe(clone: Path, base: Path) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Each skill as the confirm step shows it, and each name's folder in the clone."""
    skills, where = [], {}
    for folder in find_skills(base):
        install_name = folder.name
        _name, description, problems = skill_inventory.read_skill(folder)
        files = size = 0
        try:
            files, size = skill_installer.check_copyable(folder)
        except skill_installer.SkillCopyRefused as exc:
            files, size = exc.files, exc.size
            problems.append(skill_inventory.problem(exc.code, str(exc)))
        if not skill_inventory.NAME_RE.match(install_name):
            problems.append(skill_inventory.problem("bad_name", f"{install_name!r} can't be a skill folder's name."))
        elif install_name in where:
            problems.append(skill_inventory.problem("duplicate_name", f"Another folder in this repository is also "
                                                                      f"named {install_name!r}; only the first "
                                                                      "can be installed."))
        else:
            where[install_name] = folder.relative_to(clone).as_posix()
        skills.append({"name": install_name, "description": description, "path": folder.relative_to(clone).as_posix(),
                       "files": files, "bytes": size, "has_scripts": _has_scripts(folder), "problems": problems})
    return skills, where


async def preview(repo: str, ref: str | None = None) -> dict[str, Any]:
    slug, ref, folder = parse_repo(repo, ref)
    async with _lock:
        return await _preview(slug, ref, folder)


async def _clone(argv: list[str], home: Path, environment: dict[str, str]) -> git_clone.GitCloneResult:
    """Run the shallow clone; stop it once git has received more than the
    repo limit, or after ``CLONE_TOTAL_S`` in all."""
    over = False

    def watch(progress: git_clone.CloneProgress) -> None:
        nonlocal over
        if progress.received_bytes > MAX_REPO_BYTES and not over:
            over = True
            task.cancel()

    task = asyncio.ensure_future(git_clone.run_git_clone(argv, cwd=home, env=environment, on_progress=watch))
    try:
        return await asyncio.wait_for(task, CLONE_TOTAL_S)
    except asyncio.TimeoutError:
        raise _refused("timed_out", git_clone.FAILURES["timed_out"][1], git_clone.FAILURES["timed_out"][0])
    except asyncio.CancelledError:
        if not over:
            raise
        raise _refused("too_large", f"The repository is over {MAX_REPO_BYTES // (1024 * 1024)} MB.", 413)


async def _preview(slug: str, ref: str | None, folder: str | None) -> dict[str, Any]:
    url = f"https://github.com/{slug}.git"
    now = time.time()
    preview_id = token_source.token_hex(8)
    home = previews_dir() / preview_id
    clone = home / slug.split("/")[1]
    await asyncio.to_thread(_sweep, now)
    await asyncio.to_thread(home.mkdir, parents=True, exist_ok=True)
    kept = False
    try:
        configs, environment, secrets = await git_clone.clone_options(url)
        environment["GIT_LFS_SKIP_SMUDGE"] = "1"
        argv = ["git", *configs, "clone", "--progress", "--depth", "1", "--no-recurse-submodules",
                *(["--branch", ref] if ref else []), "--", url, str(clone)]
        result = await _clone(argv, home, environment)
        if not result.ok:
            code, message = git_clone.classify_failure(result, credential_sent=bool(secrets), ssh=False)
            raise _refused(code, message, git_clone.FAILURES[code][0])
        if await asyncio.to_thread(_tree_bytes, clone) > MAX_REPO_BYTES:
            raise _refused("too_large", f"The repository is over {MAX_REPO_BYTES // (1024 * 1024)} MB.", 413)
        head = await git(clone, "rev-parse", "HEAD")
        if not head.ok:
            raise _refused("clone_failed", git_clone.FAILURES["clone_failed"][1], 502)
        commit = head.output.strip()
        base = clone / folder if folder else clone
        if not base.is_dir() or not skill_installer.inside(base, clone):
            raise _refused("no_skills", "That folder isn't in the repository.")
        skills, where = await asyncio.to_thread(_describe, clone, base)
        if not skills:
            raise _refused("no_skills", "The repository has no SKILL.md, so it holds no skills.")
        expires = now + PREVIEW_TTL_S
        meta = {"repo": slug, "commit": commit, "clone": clone.name, "skills": where, "expires_at": expires}
        await asyncio.to_thread(write_text_durable, home / _META, json.dumps(meta))
        kept = True
    finally:
        if not kept:
            await asyncio.to_thread(shutil.rmtree, home, True)
    return {"preview_id": preview_id, "repo": slug, "commit": commit, "skills": skills,
            "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat()}


def _load(preview_id: str) -> tuple[Path, dict[str, Any]]:
    home = previews_dir() / preview_id if _ID.match(preview_id or "") else None
    try:
        meta = json.loads((home / _META).read_text(encoding="utf-8")) if home else None
    except (OSError, ValueError):
        meta = None
    if not isinstance(meta, dict) or time.time() > meta.get("expires_at", 0):
        raise _refused("preview_expired", "This preview has expired (they last 15 minutes). Preview the "
                                          "repository again.", 404)
    return home, meta


def _install(preview_id: str, names: list[str], project: Path | None, replace: bool) -> dict[str, Any]:
    home, meta = _load(preview_id)
    clone = home / meta["clone"]
    unknown = [n for n in names if n not in meta["skills"]]
    if not names or unknown:
        raise _refused("unknown_skill", f"Not in this preview: {', '.join(unknown) or 'no skill chosen'}.")
    destination = skill_installer.canonical_dir(project)
    if project is not None and not skill_installer.inside(destination, project):
        raise _refused("unsafe_destination", f"{skill_installer.PROJECT_SKILLS_REL} in this project links outside "
                                             "it; XO won't install there.")
    taken = [n for n in names if (destination / n).exists() or (destination / n).is_symlink()]
    if taken and not replace:
        raise _refused("skill_exists", f"Already installed here: {', '.join(taken)}. Replace to overwrite.", 409)
    names = list(dict.fromkeys(names))
    for name in names:      # every chosen skill is checked before any is copied: never half an install
        if not skill_installer.inside(clone / meta["skills"][name], clone):
            raise _refused("unsafe_link", f"{name}: its folder links outside the repository.")
        try:
            skill_installer.check_copyable(clone / meta["skills"][name])
        except skill_installer.SkillCopyRefused as exc:
            raise _refused(exc.code, f"{name}: {exc}")
    installed = []
    for name in names:
        target = destination / name
        try:
            skill_installer.copy_skill(clone / meta["skills"][name], target, replace=replace)
        except OSError as exc:      # disk full, or a folder made meanwhile: say what did land
            done = ", ".join(i["name"] for i in installed) or "none"
            raise _refused("install_failed", f"{name} could not be copied in ({exc.strerror or exc}). Installed "
                                             f"before it: {done}. The preview is kept, so you can try again.", 500)
        _record(target, meta["repo"], meta["commit"])
        links = (skill_installer.link_project_skill(project, name) if project is not None
                 else skill_installer.link_global_skill(name))
        installed.append({"name": name, "path": skill_inventory.shown(target, project), "links": links})
    shutil.rmtree(home, ignore_errors=True)
    where = "this project" if project is not None else "this machine"
    return {"installed": installed,
            "summary": f"Installed {len(installed)} skill{'s' if len(installed) != 1 else ''} from "
                       f"{meta['repo']} into {where}."}


def _record(target: Path, repo: str, commit: str) -> None:
    sources = skill_inventory.load_sources()
    sources[os.path.realpath(target)] = {"repo": repo, "commit": commit,
                                         "installed_at": datetime.now(timezone.utc).isoformat()}
    path = skill_inventory.sources_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_durable(path, json.dumps(sources, indent=1, sort_keys=True))


async def install(preview_id: str, names: list[str], project: Path | None, replace: bool = False) -> dict[str, Any]:
    async with _lock:
        await asyncio.to_thread(_sweep, time.time())
        return await asyncio.to_thread(_install, preview_id, names, project, replace)
