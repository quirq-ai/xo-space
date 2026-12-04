"""
Bundled-skill installer.

Copies skills shipped with this repo into the on-disk skill directory of every
installed agent. Runs at server startup. Non-fatal on missing parents or write
errors — matches the rclone/usage-sync bootstrap pattern in server.py.

Install targets are resolved from each discovered agent manifest's ``home_dir``
(no backend name is hardcoded here): a skill lands in ``<home_dir>/skills/<name>``
for every agent whose home dir exists on the host.

``link_global_skill()`` applies the same target rule to skills installed
universally by ``npx skills add -g`` (under ``~/.agents/skills/``), symlinking
them into every installed agent — including agents the skills CLI cannot
auto-detect.
"""

import os
import shutil
from pathlib import Path

from services.cowork_agent.registry.agent_registry import all_agents, get_active_agent

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_DIR = _REPO_ROOT / ".agents" / "skills"
GLOBAL_SKILLS_DIR = Path.home() / ".agents" / "skills"

# Skills to install globally so any agent in any project can invoke them.
# Each entry must match a directory under `.agents/skills/` containing a
# `SKILL.md`. Add a name here to bundle a new skill with every installed agent.
# xo-deploy: how an agent prepares a project for XO Launchpad
# (services/launchpad/flow.json is the flow it follows).
BUNDLED_SKILLS: tuple[str, ...] = ("xo-deploy",)


def install_xo_skills() -> None:
    """
    Install each bundled skill into every installed agent's skill dir.

    Always overwrites: the repo is the source of truth. Copies the full
    skill directory (SKILL.md plus any `references/` or other supporting
    files) so progressive-disclosure layouts survive the install. The
    target `skills/<name>/` is wiped first so files removed from the
    source don't linger after a re-run. Skips an agent (with a warning)
    if its `home_dir` is absent — that means the corresponding CLI isn't
    installed on this host. The one exception is the active agent: if its
    manifest sets `precreate_home_for_skills`, its home is created when
    missing (the CLI may simply not have run yet at boot, e.g. ~/.claude
    only materializes on the first `claude` invocation).
    """
    try:
        active_name = get_active_agent().name
    except Exception:  # noqa: BLE001 — non-fatal bootstrap; fall back to skip
        active_name = None

    for skill_name in BUNDLED_SKILLS:
        source = _SOURCE_DIR / skill_name
        if not source.is_dir() or not (source / "SKILL.md").is_file():
            print(f"⚠️ bundled skill source missing or invalid: {source}")
            continue

        for manifest in all_agents():
            label, home = manifest.name, manifest.home_dir
            if not home.is_dir():
                # A missing home normally means that agent's CLI isn't installed,
                # so we skip. But the *active* agent may not have created its home
                # yet at boot; when its manifest opts in, pre-create it so bundled
                # skills still land. Name-agnostic by design (modularity invariant,
                # DEVELOPING §6): gated on `active_name` + a manifest flag, never an
                # agent literal.
                if manifest.name == active_name and manifest.raw.get("precreate_home_for_skills"):
                    try:
                        home.mkdir(parents=True, exist_ok=True)
                        print(f"📁 {label} home pre-created for skill install: {home}")
                    except Exception as exc:
                        print(f"⚠️ {label} skill install skipped for {skill_name!r}: cannot create {home}: {exc}")
                        continue
                else:
                    print(f"⚠️ {label} skill install skipped for {skill_name!r}: {home} does not exist")
                    continue
            target = home / "skills" / skill_name
            try:
                if target.exists():
                    shutil.rmtree(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(source, target)
                print(f"✅ {label} skill installed: {target}")
            except Exception as exc:
                print(f"⚠️ {label} skill install failed ({target}): {exc}")


def link_global_skill(skill_name: str) -> dict[str, str]:
    """
    Symlink a universally installed skill into every installed agent's skill dir.

    ``npx skills add -g`` writes the canonical copy to ``~/.agents/skills/<name>``
    but only symlinks the agent CLIs it can auto-detect; agents it has never
    heard of get nothing. This walks every discovered manifest and creates a
    link in the agent's own machine skills folder (the first ``user`` root its
    ``skill_roots`` capability names, else ``<home_dir>/skills``) → the
    canonical copy, for agents whose home dir already exists — a missing home
    means that CLI isn't installed, and a home is never created here. An agent
    that already reads ``~/.agents/skills`` gets no link, which would load the
    skill twice. Idempotent: an existing entry — the skills CLI's own symlink
    or a real directory — is left untouched; only a dangling symlink is
    replaced. Symlinks are relative, matching the skills CLI's own convention.

    Returns per-agent outcomes:
    ``{agent: "linked" | "already_installed" | "conflict" | "no_home" | "failed"}``.
    """
    from services.cowork_agent import skill_inventory   # imports the adapters; the boot installer doesn't need them

    source = GLOBAL_SKILLS_DIR / skill_name
    outcomes: dict[str, str] = {}
    if not (source / "SKILL.md").is_file():
        print(f"⚠️ global skill source missing or invalid: {source}")
        return outcomes

    runtimes = {r.id: r for r in skill_inventory.runtimes()}
    for manifest in all_agents():
        label = manifest.name
        runtime = runtimes.get(label)
        if runtime is None or not manifest.home_dir.is_dir():
            outcomes[label] = "no_home"
            continue
        folders = [root for root, level in runtime.roots(None) if level == "user"]
        target = (folders[0] if folders else manifest.home_dir / "skills") / skill_name
        try:
            if any(_same_folder(folder, GLOBAL_SKILLS_DIR) for folder in folders):
                outcomes[label] = "already_installed"
                continue
            outcomes[label] = _link(source, target)
            if outcomes[label] == "linked":
                print(f"✅ {label} skill linked: {target} → {source}")
        except OSError as exc:
            print(f"⚠️ {label} skill link failed ({target}): {exc}")
            outcomes[label] = "failed"
    return outcomes


def _same_folder(a: Path, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def inside(path: Path, root: Path) -> bool:
    """``path``, every link resolved, is ``root`` or below it."""
    real, top = os.path.realpath(path), os.path.realpath(root)
    return real == top or real.startswith(top + os.sep)


# ── Project installs and copies ───────────────────────────────────────────

#: Where a project's installed skills live: one copy, linked into each
#: runtime's own project folder (the ``npx skills`` convention).
PROJECT_SKILLS_REL = Path(".agents") / "skills"
#: Bounds on one skill copied in: files, bytes.
MAX_SKILL_FILES = 2000
MAX_SKILL_BYTES = 25 * 1024 * 1024      # fonts and images make real skills a few MB


def canonical_dir(project: Path | None) -> Path:
    """Where an installed skill's one copy goes: the project's, or the machine's."""
    return project / PROJECT_SKILLS_REL if project is not None else GLOBAL_SKILLS_DIR


def _link(source: Path, target: Path) -> str:
    """Link ``target`` to ``source`` (relative); an existing entry is left
    alone (``already_installed`` when it is this skill, ``conflict`` when it
    is another skill of the same name, which that runtime keeps loading), a
    dangling link replaced."""
    if target.is_symlink() and not target.exists():
        target.unlink()
    if target.exists():
        return "already_installed" if _same_folder(target, source) else "conflict"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(os.path.relpath(source, target.parent), target_is_directory=True)
    return "linked"


def link_project_skill(project: Path, skill_name: str) -> dict[str, str]:
    """Link ``<project>/.agents/skills/<name>`` into each installed runtime's
    project skills folder, as ``link_global_skill`` does for the machine.

    ``{runtime: "linked" | "already_installed" | "conflict" | "not_linked" | "failed"}``:
    ``already_installed`` for a runtime that already sees the skill in one of
    its project folders (the copy's own, or a link made for another runtime,
    such as one that also reads ``.claude/skills``), so no runtime loads it
    twice; ``conflict`` when its folder holds another skill of that name;
    ``not_linked`` for one whose project folders XO doesn't know, or whose
    folder links outside the project (never written through).
    """
    from services.cowork_agent import skill_inventory   # imports the adapters; the boot installer doesn't need them

    source = canonical_dir(project) / skill_name
    outcomes: dict[str, str] = {}
    for runtime in skill_inventory.runtimes():
        folders = [root for root, level in runtime.roots(project) if level == "project"] if runtime.project_skills else []
        if not folders:
            outcomes[runtime.id] = "not_linked"
            continue
        if any((folder / skill_name).exists() and _same_folder(folder / skill_name, source) for folder in folders):
            outcomes[runtime.id] = "already_installed"
            continue
        if not inside(folders[0], project):
            print(f"⚠️ {runtime.id} project skills folder {folders[0]} links outside the project; not linked")
            outcomes[runtime.id] = "not_linked"
            continue
        target = folders[0] / skill_name
        try:
            outcomes[runtime.id] = _link(source, target)
        except OSError as exc:
            print(f"⚠️ {runtime.id} project skill link failed ({target}): {exc}")
            outcomes[runtime.id] = "failed"
    return outcomes


class SkillCopyRefused(ValueError):
    """A skill folder XO won't copy in; ``code`` says why, ``files`` and
    ``size`` what it holds."""

    def __init__(self, code: str, message: str, files: int = 0, size: int = 0) -> None:
        super().__init__(message)
        self.code, self.files, self.size = code, files, size


def check_copyable(folder: Path) -> tuple[int, int]:
    """``(files, bytes)`` of a skill folder; ``SkillCopyRefused`` for a link
    leading outside it, or past the bounds."""
    root = os.path.realpath(folder)
    files = size = 0
    escape = None
    for current, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs + names:
            path = os.path.join(current, name)
            if os.path.islink(path):
                real = os.path.realpath(path)
                if escape is None and real != root and not real.startswith(root + os.sep):
                    escape = os.path.relpath(path, folder)
        for name in names:
            path = os.path.join(current, name)
            if not os.path.islink(path):
                files += 1
                size += os.lstat(path).st_size
    if escape is not None:
        raise SkillCopyRefused("unsafe_link", f"{escape} links outside the skill's folder.", files, size)
    if files > MAX_SKILL_FILES or size > MAX_SKILL_BYTES:
        raise SkillCopyRefused("skill_too_large", f"A skill may hold at most {MAX_SKILL_FILES} files and "
                                            f"{MAX_SKILL_BYTES // (1024 * 1024)} MB.", files, size)
    return files, size


def copy_skill(source: Path, target: Path, *, replace: bool) -> None:
    """Copy a checked skill folder to ``target`` as plain files (links kept
    as links, all inside it). It is staged beside ``target`` and renamed in;
    an existing ``target`` is replaced only when asked."""
    check_copyable(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.installing"
    if staging.exists() or staging.is_symlink():
        shutil.rmtree(staging) if staging.is_dir() and not staging.is_symlink() else staging.unlink()
    shutil.copytree(source, staging, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    try:
        if target.exists() or target.is_symlink():
            if not replace:
                raise FileExistsError(target)
            shutil.rmtree(target) if target.is_dir() and not target.is_symlink() else target.unlink()
        os.rename(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
