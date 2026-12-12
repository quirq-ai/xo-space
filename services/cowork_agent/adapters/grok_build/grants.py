"""Owner-approved, exact Grok permissions for XO thread tools."""

import asyncio
import fcntl
import hashlib
import os
import re
import tempfile
import tomllib
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path
from uuid import uuid4

from services.cowork_agent.adapters.contract import Question, RuntimeFailure

# Changes to the thread catalog require an explicit review of this home-wide grant.
TOOLS = """reply update_status report submit_result react no_reply_needed ask fetch_thread fetch_timeline
fetch_messages set_thread_resolved rename_thread set_thread_label read_memory withdraw_ask add_todo
update_todo list_todos share_files read_state create_job list_jobs cancel_job create_persona list_personas
wake_me cancel_wake lease release list_models""".split()
RULES = [f"MCPTool(xo_comms__{name})" for name in TOOLS]
YES = "Allow these tools"
MARK = "# XO thread grants"
_END = "# End XO thread grants"
_prompt = asyncio.Lock()


def config(env):
    home = env.get("GROK_HOME") or os.getenv("GROK_HOME") or Path(env.get("HOME") or Path.home()) / ".grok"
    return Path(home).expanduser().resolve() / "config.toml"


def _read(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Expected a regular config file")
    try:
        return path.read_bytes().decode()
    except FileNotFoundError:
        return ""


def _permissions(text):
    section = tomllib.loads(text).get("permission", {})
    if not isinstance(section, dict):
        raise ValueError("Invalid permission table")
    for key in ("allow", "deny", "ask"):
        rules = section.get(key, [])
        if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
            raise ValueError("Invalid permission list")
    if not isinstance(section.get("rules", []), list):
        raise ValueError("Invalid permission rules")
    return section


def _missing(section):
    patterns = []
    for rule in section.get("rules", []):
        if (not isinstance(rule, dict) or rule.get("action") not in ("allow", "deny", "ask")
                or not isinstance(rule.get("pattern", "*"), str)):
            raise ValueError("Invalid permission rule")
        if rule.get("tool") == "mcp":
            patterns.append((rule.get("action"), rule.get("pattern", "*")))
    for action in ("allow", "deny", "ask"):
        for rule in section.get(action, []):
            rule = rule.strip()
            if rule in ("*", "MCPTool", "mcp__*", "mcp__xo_comms"):
                patterns.append((action, "*"))
            elif rule.startswith("mcp__"):
                patterns.append((action, rule[5:]))
            elif rule.startswith("MCPTool(") and rule.endswith(")"):
                patterns.append((action, rule[8:-1].strip()))
    missing = []
    for name, grant in zip(TOOLS, RULES):
        actions = {a for a, p in patterns if fnmatchcase("xo_comms__" + name, p)}
        if actions - {"allow"}:
            raise ValueError("Conflicting permission rule")
        if not actions:
            missing.append(grant)
    return missing


def _block(kind, rules):
    body = "".join(f'    "{rule}",\n' for rule in rules)
    digest = hashlib.sha256((kind + body).encode()).hexdigest()[:16]
    return f"\n{MARK} {kind} {digest}\n{body}{_END}\n"


def _insert(text, missing):
    before = tomllib.loads(text)
    section = before.get("permission", {})
    if MARK in text or _END in text:
        raise ValueError("Existing XO grants changed")
    if "permission" not in before:
        result = text + '\n[permission]\nallow = [' + _block("table", missing) + ']\n'
    else:
        existing = "allow" in section
        pattern = r"^[ \t]*allow\s*=\s*\[" if existing else r"^[ \t]*\[\s*permission\s*\][^\n]*"
        expected = {**before, "permission": {**section, "allow": missing + section.get("allow", [])}}
        for match in re.finditer(pattern, text, re.M):
            addition = _block("items", missing) if existing else "\nallow = [" + _block("key", missing) + "]"
            result = text[:match.end()] + addition + text[match.end():]
            try:
                if tomllib.loads(result) == expected:
                    return result
            except tomllib.TOMLDecodeError:
                continue
        raise ValueError("Cannot safely extend permission.allow")
    _permissions(result)
    return result


def _remove(text):
    section = _permissions(text)
    if MARK not in text and _END not in text:
        return text
    if text.count(MARK) != 1 or text.count(_END) != 1:
        raise ValueError("Ambiguous ownership")
    block = text[text.index(MARK) - 1:text.index(_END) + len(_END) + 1]
    owned = [r for r in RULES if f'    "{r}",\n' in block]
    kind = next((k for k in ("items", "key", "table") if _block(k, owned) == block), None)
    allowed = section.get("allow", [])
    if not kind or not owned or any(allowed.count(r) != 1 for r in owned):
        raise ValueError("Edited XO grants")
    remaining = [r for r in allowed if r not in owned]
    remove = block
    if not remaining and kind != "items" and "\nallow = [" + block + "]" in text:
        remove = "\nallow = [" + block + "]"
        if kind == "table" and len(section) == 1 and "\n[permission]" + remove + "\n" in text:
            remove = "\n[permission]" + remove + "\n"
    result = text.replace(remove, "", 1)
    if _permissions(result).get("allow", []) != remaining:
        raise ValueError("Unexpected permission change")
    return result


def _replace(path, before, after):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        fd, name = tempfile.mkstemp(dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(after.encode())
                out.flush()
                os.fsync(out.fileno())
            latest = _read(path)
            if latest == after:
                return
            if latest != before:
                raise ValueError("Config changed during consent")
            if path.exists():
                temporary.chmod(path.stat().st_mode & 0o777)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    finally:
        os.close(directory)


async def ensure(path, host):
    async with _prompt:
        try:
            before = await asyncio.to_thread(_read, path)
            missing = _missing(_permissions(before))
            if not missing:
                return
            after = _insert(before, missing)
            names = ", ".join(name for name, rule in zip(TOOLS, RULES) if rule in missing)
            question = {"id": "grants", "multi": False, "secret": False,
                        "question": f"Allow {len(missing)} XO thread tools in {path} for all Grok sessions?",
                        "options": [{"label": "No", "recommended": True, "description": "Keep current settings."},
                                    {"label": YES, "description": "Skip individual reviews until XO sign-out. "
                                     "Applies to any server named xo_comms. Tools include " + names + "."}]}
            answer = await host.answer_question(Question(request_id=uuid4().hex, run=None, questions=(question,)))
            if answer and answer.get("grants") == YES:
                await asyncio.to_thread(_replace, path, before, after)
        except (OSError, ValueError) as exc:
            raise RuntimeFailure("spec_refused", f"Check {path} for invalid or conflicting XO permissions.") from exc


@contextmanager
def removing_on_success(path):
    before = _read(path)
    after = _remove(before)
    yield
    if after != before:
        _replace(path, before, after)
