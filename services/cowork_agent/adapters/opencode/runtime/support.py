"""What OpenCode supports beyond the ACP base: its own spec fields, its feature list and its minimum version."""

from __future__ import annotations

import re
from dataclasses import replace

from services.cowork_agent.adapters import contract as c

from .tools import own_deny

MIN_VERSION = (2, 5, 0)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
MODES = ("ask", "accept_edits", "deny_unasked", "auto", "bypass")


def require_version(version: str | None) -> None:
    found = _VERSION.search(version or "")
    if not found:
        raise c.RuntimeFailure("protocol", f"Couldn't read OpenCode's version from {version!r}")
    if tuple(map(int, found.groups())) < MIN_VERSION:
        wanted = ".".join(map(str, MIN_VERSION))
        raise c.RuntimeFailure("cli_too_old", f"OpenCode {found.group(0)} is too old: XO needs {wanted} or newer")


def _item(feature: str, mechanism: str, *, support: str = "native", enforced_by: str = "cli") -> c.SupportItem:
    return c.SupportItem(feature=feature, support=support, mechanism=mechanism, enforced_by=enforced_by)


def _handled(spec: c.SessionSpec) -> list[c.SupportItem]:
    items = []
    if spec.add_dirs:
        items.append(_item("add_dirs", "ACP additionalDirectories"))
    if spec.isolation != "user":
        items.append(_item("isolated", "OPENCODE_CONFIG_DIR and OPENCODE_DISABLE_PROJECT_CONFIG"))
    if not spec.persist:
        items.append(_item("ephemeral", "session/delete on close", support="emulated", enforced_by="host"))
    if spec.system_prompt:
        items.append(_item("system_prompt", "OpenCode's own instructions or agent prompt"))
    if spec.system_prompt and spec.system_prompt.mode == "replace":
        items.append(_item("replace_prompt", "an agent whose system prompt replaces OpenCode's"))
    return items


def check(base_check, spec: c.SessionSpec) -> c.SupportReport:
    # a Try's agent may deny more than the read-only set: XO's gate refuses those calls (session._refused)
    own = {ref for ref in spec.tools.deny if own_deny(ref)} if spec.orchestration == "coordinator" else set()
    tools = replace(spec.tools, deny=tuple(ref for ref in spec.tools.deny if ref not in own))
    report = base_check(replace(spec, add_dirs=(), isolation="user", persist=True, system_prompt=None, tools=tools))
    handled = _handled(spec)
    weak = [i.feature for i in handled if spec.strict and i.support != "native"]
    result = c.SupportReport(items=(*report.items, *handled))
    if weak:
        raise c.SpecRefused(f"opencode cannot enforce {', '.join(weak)}", result)
    return result


def features(listed: c.FeatureList) -> c.FeatureList:
    native = {key: c.FeatureSupport(support="native") for key in
              ("add_dirs", "isolation", "runs.stop", "update.model", "update.effort", "input.images")}
    native["models"] = c.FeatureSupport(support="native", behaviour="default_is_last_used",
                                        note="OpenCode's default is the model it used last")
    native["persist"] = c.FeatureSupport(support="emulated", note="A session that isn't kept is deleted when it closes")
    native["permissions.auto"] = c.FeatureSupport(support="native", note="approves all not denied; no classifier")
    return replace(listed, features={**listed.features, **native})
