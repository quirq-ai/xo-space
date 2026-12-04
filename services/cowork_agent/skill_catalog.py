"""
On-demand skill install catalog.

Backs ``GET /api/skills/catalog`` and ``POST /api/skills/install``. The catalog
file (``config/skills/catalog.json``) is the server-side source of truth
mapping a skill name to one or more commands; clients only ever send a
name, and command text is never returned to them (entries may embed tokens or
host paths). Commands run through ``utils.commands`` as argv lists — there is
no shell, so a catalog entry can never chain, pipe or redirect. Distinct from ``skill_installer.py``, which copies repo-bundled
skills at startup.

Catalog entry shape (one of ``command``/``commands`` is required):

    name             required, unique
    description      optional
    command          one command: an argv list (preferred) or a string that
                     is split with POSIX quoting and no shell
    commands         non-empty list of such commands, run sequentially,
                     stopping at the first failure; a string containing a
                     shell operator (&&, |, ;, >, <, `, $() makes the entry
                     invalid
    timeout_seconds  optional, default 300 — applies per command
    cwd              optional working directory for every command
    skills           optional list of the skill folder names the entry installs;
                     each is linked into every installed runtime afterwards
    scopes           optional, ``["global"]`` (the default) or
                     ``["global", "project"]``: a project install runs the
                     commands in the project's folder, with ``{scope_flag}``
                     (``-g`` for global) dropped, so ``npx skills add <repo>
                     --yes {scope_flag}`` serves both
    success_message  optional human-authored line returned as ``summary`` on
                     success (same placeholders as commands are expanded); a
                     default is used when omitted. Failure always returns a
                     generic ``Failed to install <name>.`` line.

A missing or malformed catalog degrades to an empty catalog with a printed
warning; invalid entries are skipped, valid ones kept — matches the non-fatal
bootstrap pattern of ``skill_installer.py``.

``install_startup_skills()`` reuses the same catalog to install an agent's
boot-time skills, declared per agent in
``config/agents/<name>/settings.json`` → ``startup_skills``.
"""

import asyncio
import json
import re
from pathlib import Path

from services.cowork_agent.registry import agent_registry
from services.cowork_agent.registry.settings import load_agent_config
from utils.commands import CommandSpec, CommandSpecError, run_spec

_REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_PATH = _REPO_ROOT / "config" / "skills" / "catalog.json"

DEFAULT_TIMEOUT_SECONDS = 300
_SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_OUTPUT_CAP = 10_000  # chars kept per stream per step

# One lock per skill name, guarding against concurrent installs of the same
# skill. In-process only — like chat_state.py, this does not coordinate across
# multiple workers.
_locks: dict[str, asyncio.Lock] = {}


class UnknownSkillError(KeyError):
    """Requested skill name is not in the catalog."""


class InstallInProgressError(RuntimeError):
    """An install for this skill name is already running in this process."""


class ScopeUnsupportedError(ValueError):
    """The entry can't install into a project (its ``scopes`` lack ``project``)."""


SCOPES = ("global", "project")
SCOPE_FLAG = "{scope_flag}"


def load_catalog() -> dict[str, dict]:
    """Read and validate the catalog file. Returns ``{name: entry}``."""
    try:
        raw = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"⚠️ skill catalog unreadable ({CATALOG_PATH}): {exc}")
        return {}

    entries = raw.get("skills") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        print(f"⚠️ skill catalog malformed ({CATALOG_PATH}): expected {{\"skills\": [...]}}")
        return {}

    catalog: dict[str, dict] = {}
    for entry in entries:
        normalized = _normalize(entry)
        if normalized is None:
            label = entry.get("name", "<unnamed>") if isinstance(entry, dict) else "<not an object>"
            print(f"⚠️ skill catalog: skipping invalid entry {label!r} in {CATALOG_PATH}")
            continue
        catalog[normalized["name"]] = normalized
    return catalog


async def install(name: str, agent: str | None = None, project: Path | None = None) -> dict:
    """Run the catalogued commands for ``name`` sequentially, fail-fast.

    Raises ``UnknownSkillError`` for names not in the catalog and
    ``InstallInProgressError`` if this process is already installing ``name``.
    A failing or timed-out command is not an exception — it is reported in the
    returned result (top-level ``ok`` is True only if every step succeeded).
    Placeholders resolve from ``agent``, else the active agent. With
    ``project``, the commands run in that folder for a project install (so a
    tool such as ``npx`` there resolves the project's own ``node_modules`` and
    ``.npmrc``: a project install trusts the project, as opening it does)
    (``ScopeUnsupportedError`` when the entry doesn't offer one). After every
    step succeeds, each of the entry's ``skills`` is linked into every
    installed runtime; ``links`` says how each runtime came out.
    """
    entry = load_catalog().get(name)
    if entry is None:
        raise UnknownSkillError(name)
    if project is not None and "project" not in entry["scopes"]:
        raise ScopeUnsupportedError(name)

    lock = _lock_for(name)
    if lock.locked():
        raise InstallInProgressError(name)

    async with lock:
        steps: list[dict] = []
        ok = True
        for index, spec in enumerate(entry["specs"]):
            try:
                tokens = [t.replace(SCOPE_FLAG, "" if project is not None else "-g") for t in spec.argv
                          if not (project is not None and t == SCOPE_FLAG)]
                rendered = spec.with_argv([_expand_placeholders(token, agent) for token in tokens])
                if project is not None:
                    rendered = CommandSpec(argv=rendered.argv, cwd=str(project), env=rendered.env,
                                           timeout=rendered.timeout, log_path=rendered.log_path,
                                           log_label=rendered.log_label)
            except Exception as exc:
                steps.append(_step_result(index, ok=False, exit_code=None, stdout="",
                                          stderr=f"placeholder expansion failed: {exc}",
                                          duration=0.0, timed_out=False))
                print(f"⚠️ skill install {name!r} step {index + 1}: placeholder expansion failed: {exc}")
                ok = False
                break
            step = await _run_step(index, rendered)
            steps.append(step)
            if not step["ok"]:
                detail = step["stderr"].strip() or step["stdout"].strip()
                print(
                    f"⚠️ skill install {name!r} step {index + 1}/{len(entry['commands'])} failed "
                    f"(exit={step['exit_code']}, timed_out={step['timed_out']})"
                    + (f": {detail[-2000:]}" if detail else "")
                )
                ok = False
                break
        steps_total = len(entry["commands"])
        summary = (
            _success_summary(name, entry["success_message"], agent)
            if ok
            else f"Failed to install {name!r}."
        )
        links = await asyncio.to_thread(_link_all, entry["skills"], project) if ok else {}
        return {
            "name": name,
            "ok": ok,
            "summary": summary,
            "links": links,
            "steps": steps,
            "steps_total": steps_total,
            "steps_run": len(steps),
        }


#: When one runtime's links differ between an entry's skills, the one shown is the worst.
_LINK_ORDER = ("failed", "conflict", "not_linked", "no_home", "linked", "already_installed")


def _link_all(skills: list[str], project: Path | None) -> dict[str, str]:
    """Link each installed skill into every runtime; per runtime, the worst outcome."""
    from services.cowork_agent import skill_installer

    merged: dict[str, str] = {}
    for skill in skills:
        if project is not None:
            outcomes = skill_installer.link_project_skill(project, skill)
        else:
            outcomes = skill_installer.link_global_skill(skill)
        for runtime, outcome in outcomes.items():
            seen = merged.get(runtime)
            if seen is None or _LINK_ORDER.index(outcome) < _LINK_ORDER.index(seen):
                merged[runtime] = outcome
    return merged


async def install_startup_skills() -> None:
    """Install each local agent's declared boot-time skills (``startup_skills`` in its settings.json)."""
    for agent_name in agent_registry.local_agents():
        await _install_declared(agent_name)


async def _install_declared(agent_name: str) -> None:
    """Install ``agent_name``'s ``startup_skills`` (catalog names); a failure is logged, never raised."""
    try:
        config = load_agent_config(agent_name)
    except Exception as exc:
        print(f"⚠️ startup skills: could not read {agent_name}'s config (non-fatal): {exc}")
        return

    declared = config.get("startup_skills")
    if declared is None:
        return
    if not isinstance(declared, list):
        print(
            f"⚠️ startup skills: {agent_name}/settings.json 'startup_skills' must be a "
            f"list of catalog names — got {type(declared).__name__}, skipping"
        )
        return

    names = [n.strip() for n in declared if isinstance(n, str) and n.strip()]
    if not names:
        return

    print(f"🔧 Startup skills ({agent_name}): {', '.join(names)}")
    for name in names:
        try:
            result = await install(name, agent_name)
        except UnknownSkillError:
            print(f"⚠️ startup skill {name!r} is not in {CATALOG_PATH} — skipping")
            continue
        except InstallInProgressError:
            print(f"⚠️ startup skill {name!r} is already installing — skipping")
            continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"⚠️ startup skill {name!r} failed (non-fatal): {exc}")
            continue

        if result["ok"]:
            print(f"✅ startup skill {name!r} installed")
        else:
            # install() already logged the failing step's exit code and output.
            print(f"⚠️ startup skill {name!r} install failed (non-fatal)")


def _success_summary(name: str, message: str | None, agent: str | None = None) -> str:
    """Success line for the response.

    Returns the catalog's human-authored ``success_message`` (with the same
    ``{skills_dir}``-style placeholders expanded), or a default when the entry
    sets none. Best-effort on expansion: display text must never fail an
    install that already succeeded, so a placeholder error falls back to the
    raw message. Plain messages (no ``{`` ) never touch the registry.
    """
    if not message:
        return f"Installed {name!r}."
    try:
        return _expand_placeholders(message, agent)
    except Exception:
        return message


def _expand_placeholders(command: str, agent_name: str | None = None) -> str:
    """Substitute known ``{token}`` placeholders from ``agent_name``'s manifest, else the active agent's.

    Supported tokens (resolved from that manifest, so the catalog never
    names a backend):

        {skills_dir}  — ``<home_dir>/skills`` for that agent
        {home_dir}    — that agent's home directory
        {agent_name}  — that agent's name

    Unknown ``{...}`` sequences are left verbatim so a literal brace in a
    command survives. Tokens are only resolved lazily if the command actually
    contains one, so placeholder-free commands never touch the registry.
    """
    if "{" not in command:
        return command

    agent = agent_registry.get_agent(agent_name) if agent_name else agent_registry.get_active_agent()
    tokens = {
        "skills_dir": str(agent.home_dir / "skills"),
        "home_dir": str(agent.home_dir),
        "agent_name": agent.name,
    }

    class _Passthrough(dict):
        def __missing__(self, key):
            return "{" + key + "}"

    return command.format_map(_Passthrough(tokens))


def _lock_for(name: str) -> asyncio.Lock:
    return _locks.setdefault(name, asyncio.Lock())


def _to_spec(step, cwd, timeout) -> CommandSpec | None:
    """One catalog step as a validated CommandSpec: an argv list, or a string
    split without a shell. The entry's cwd and timeout ride on every step, so
    the runner gets them from the spec and they are validated once, by the
    same rules as every other data-driven command. None means the step is
    invalid (and so is its entry)."""
    if isinstance(step, list):
        obj: dict = {"argv": step}
    elif isinstance(step, str):
        obj = {"command": step}
    else:
        return None
    if cwd is not None:
        obj["cwd"] = cwd
    obj["timeout"] = timeout
    try:
        return CommandSpec.from_json(obj)
    except CommandSpecError as exc:
        print(f"⚠️ skill catalog: rejected command {step!r}: {exc}")
        return None


def _normalize(entry) -> dict | None:
    """Validate one raw catalog entry; None means invalid (skip it).

    `specs` is what runs; `commands`, `cwd` and `timeout_seconds` are the same
    facts read back out of the specs for callers and tests that want plain data."""
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        return None

    command, commands = entry.get("command"), entry.get("commands")
    if command is not None and commands is None:
        raw_steps = [command]
    elif command is None and isinstance(commands, list) and commands:
        raw_steps = list(commands)
    else:
        return None

    timeout = entry.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    cwd = entry.get("cwd")
    if timeout is None:
        return None  # an explicit null is a broken entry, not "use the default"
    specs: list[CommandSpec] = []
    for step in raw_steps:
        spec = _to_spec(step, cwd, timeout)
        if spec is None:
            return None
        specs.append(spec)

    success_message = entry.get("success_message")
    if success_message is not None and not isinstance(success_message, str):
        return None
    skills = entry.get("skills", [])
    if not isinstance(skills, list) or not all(isinstance(x, str) and _SKILL_NAME.match(x) for x in skills):
        return None
    scopes = entry.get("scopes", ["global"])
    if not isinstance(scopes, list) or not scopes or any(x not in SCOPES for x in scopes):
        return None

    return {
        "name": name.strip(),
        "description": entry.get("description") or "",
        "specs": specs,
        "commands": [s.argv for s in specs],
        "timeout_seconds": specs[0].timeout,
        "cwd": specs[0].cwd,
        "success_message": success_message,
        "skills": list(skills),
        "scopes": list(dict.fromkeys(scopes)),
    }


async def _run_step(index: int, spec: CommandSpec) -> dict:
    """One catalog step through the shared runner: a validated spec, no
    shell, streams kept apart so the response keeps the stdout / stderr /
    exit_code shape it has always had."""
    result = await run_spec(spec, separate_stderr=True)
    if result.binary_missing or result.exception is not None:
        reason = result.exception or result.output
        return _step_result(index, ok=False, exit_code=None, stdout="",
                            stderr=f"failed to start command: {reason}",
                            duration=result.duration_seconds, timed_out=False)
    if result.timed_out:
        # nothing usable was captured; exit_code is the kill signal (e.g. -9)
        return _step_result(index, ok=False, exit_code=result.returncode, stdout="", stderr="",
                            duration=result.duration_seconds, timed_out=True)
    return _step_result(
        index,
        ok=result.ok,
        exit_code=result.returncode,
        stdout=result.output[:_OUTPUT_CAP],
        stderr=result.stderr[:_OUTPUT_CAP],
        duration=result.duration_seconds,
        timed_out=False,
    )


def _step_result(index, *, ok, exit_code, stdout, stderr, duration, timed_out) -> dict:
    return {
        "index": index,
        "ok": ok,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "duration_seconds": round(duration, 3),
        "timed_out": timed_out,
    }
