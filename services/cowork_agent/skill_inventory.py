"""The skills a project's agents load, read where each runtime loads them
(``GET /api/xo-projects/{project_id}/skills``).

Each installed runtime (its manifest's ``home_dir`` exists, the installer's
rule) says where it looks through its optional ``skill_roots`` adapter
capability: ``LABEL`` and ``roots(project) -> [(folder, level)]``. A runtime
without one is read at ``<home_dir>/skills`` only (where XO's installer
puts skills for every runtime) and is marked ``project_skills: false``.
This module names no runtime.

A skill is ``<root>/<folder>/SKILL.md``: one level deep, dot-folders
skipped, links followed. Only ``name`` and ``description`` are read from the
front matter; the body never leaves the server. Every read is bounded, and
nothing is cached: the page reads on open and on refresh. Blocking: callers
run it in a thread.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from services.cowork_agent.adapters.loader import try_load_capability
from services.cowork_agent.registry.agent_registry import all_agents
from services.storage.layout import skills_dir

CAPABILITY = "skill_roots"
LEVELS = ("project", "user", "system")
SKILL_FILE = "SKILL.md"
#: Bounds: skill folders read per root, bytes read per SKILL.md, rows listed.
MAX_PER_ROOT = 200
MAX_SKILL_BYTES = 64 * 1024
MAX_ROWS = 2000
MAX_DESCRIPTION = 1024
#: A skill folder's name, as installed: what every runtime keys a skill on.
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)

Roots = Callable[[Path | None], list[tuple[Path, str]]]


@dataclass(frozen=True)
class Runtime:
    id: str
    label: str
    project_skills: bool
    roots: Roots


def _default_roots(home: Path) -> Roots:
    return lambda _project: [(home / "skills", "user")]


def runtimes() -> list[Runtime]:
    """Each runtime installed on this machine, with where it looks for skills."""
    found = []
    for manifest in all_agents():
        if not manifest.home_dir.is_dir():
            continue
        module = try_load_capability(CAPABILITY, agent=manifest.name)
        if module is None:
            found.append(Runtime(manifest.name, manifest.name, False, _default_roots(manifest.home_dir)))
        else:
            found.append(Runtime(manifest.name, getattr(module, "LABEL", manifest.name), True, module.roots))
    return found


def problem(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **extra}


def read_skill(folder: Path) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    """``(name, description, problems)`` from ``folder/SKILL.md``'s front
    matter; the name is None when the file gives none."""
    try:
        with open(folder / SKILL_FILE, "rb") as handle:
            data = handle.read(MAX_SKILL_BYTES + 1)
    except OSError as exc:
        return None, None, [problem("unreadable", f"SKILL.md could not be read: {exc.strerror or exc}.")]
    problems = []
    if len(data) > MAX_SKILL_BYTES:
        problems.append(problem("too_large", f"SKILL.md is over {MAX_SKILL_BYTES // 1024} KB; only its start was read."))
        data = data[:MAX_SKILL_BYTES]
    match = _FRONT.match(data.decode("utf-8", errors="replace"))
    try:
        meta = yaml.safe_load(match.group(1)) if match else None
    except yaml.YAMLError:
        meta = None
    if not isinstance(meta, dict):
        problems.append(problem("bad_front_matter", "SKILL.md doesn't start with front matter (--- name, "
                                                    "description ---) that can be read."))
        return None, None, problems
    name = meta.get("name") if isinstance(meta.get("name"), str) and meta["name"].strip() else None
    description = meta.get("description")
    if isinstance(description, str) and description.strip():
        description = description.strip()[:MAX_DESCRIPTION]
    else:
        description = None
        problems.append(problem("no_description", "The front matter has no description, so agents can't tell "
                                                  "when to use this skill."))
    return (name.strip() if name else None), description, problems


def scan_root(root: Path) -> tuple[list[Path], list[dict[str, Any]], bool]:
    """``(skill folders, problems, truncated)`` of one root. A root that
    isn't there is normal and says nothing."""
    if root.is_symlink() and not root.exists():
        return [], [problem("broken_link", "This skills folder is a link to something that isn't there.",
                            root=str(root))], False
    if not root.is_dir():
        return [], [], False
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return [], [problem("unreadable_root", f"This skills folder could not be read: {exc.strerror or exc}.",
                            root=str(root))], False
    folders, problems = [], []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_symlink() and not entry.exists():
            problems.append(problem("broken_link", f"{entry.name} links to something that isn't there.",
                                    root=str(root)))
            continue
        if not entry.is_dir() or not (entry / SKILL_FILE).is_file():
            continue
        if len(folders) == MAX_PER_ROOT:
            return folders, problems, True
        folders.append(entry)
    return folders, problems, False


def shown(path: Path, project: Path | None) -> str:
    """A path as the page shows it: inside the project relative to it,
    inside the home folder from ``~``."""
    if project is not None:
        try:
            return path.relative_to(project).as_posix()
        except ValueError:
            pass
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def sources_file() -> Path:
    return skills_dir() / "sources.json"


def load_sources() -> dict[str, dict[str, Any]]:
    """Where each skill installed from GitHub came from, by its folder's real path."""
    try:
        data = json.loads(sources_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def listing(project_id: str, project: Path) -> dict[str, Any]:
    found = runtimes()
    sources = load_sources()
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    problems: list[dict[str, Any]] = []
    truncated = False
    for runtime in found:
        for root, level in runtime.roots(project):
            if level not in LEVELS:
                continue
            folders, root_problems, cut = scan_root(root)
            truncated |= cut
            for item in root_problems:
                item["root"] = shown(Path(item["root"]), project)
                if item not in problems:
                    problems.append(item)
            for folder in folders:
                name, description, skill_problems = read_skill(folder)
                if name and name != folder.name:
                    skill_problems.append(problem("name_mismatch", f"The front matter names it {name!r}, but its "
                                                                   f"folder is {folder.name!r}."))
                key = (name or folder.name, level)
                row = rows.get(key)
                if row is None:
                    if len(rows) == MAX_ROWS:
                        truncated = True
                        continue
                    source = sources.get(os.path.realpath(folder))
                    row = rows[key] = {"name": key[0], "description": description, "level": level, "seen_by": [],
                                       "source": {"repo": source.get("repo"), "commit": source.get("commit")}
                                       if isinstance(source, dict) else None,
                                       "problems": skill_problems}
                if all(seen["runtime"] != runtime.id for seen in row["seen_by"]):
                    row["seen_by"].append({"runtime": runtime.id, "path": shown(folder / SKILL_FILE, project)})
    skills = sorted(rows.values(), key=lambda r: (LEVELS.index(r["level"]), r["name"].lower(), r["name"]))
    return {
        "project": project_id,
        "runtimes": [{"id": r.id, "label": r.label, "project_skills": r.project_skills} for r in found],
        "skills": skills,
        "problems": problems,
        "truncated": truncated,
    }
