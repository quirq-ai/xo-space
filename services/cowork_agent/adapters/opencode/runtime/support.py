"""What OpenCode supports beyond the ACP base: its own spec fields, its feature list and its minimum version."""

from __future__ import annotations

import re
from dataclasses import replace

from services.cowork_agent.adapters import contract as c

MIN_VERSION = (2, 5, 0)
AUTH_ENV = ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENCODE_API_KEY",
            "OPENCODE_PASSWORD")
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# no auto_reviewed: OpenCode's auto has no classifier for XO's checks to sit on top of
MODES = ("ask", "accept_edits", "deny_unasked", "auto", "bypass")
NO_AUTO_XO = "OpenCode has no Auto + XO; set this thread to Auto or Dangerously Skip."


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
    if spec.permissions.mode == "auto_reviewed":         # other unlisted modes: the base check refuses them
        refused = _item("permissions.mode", "Unsupported permission mode", support="refused", enforced_by="none")
        raise c.SpecRefused(NO_AUTO_XO, c.SupportReport(items=(refused,)))
    report = base_check(replace(spec, add_dirs=(), isolation="user", persist=True, system_prompt=None))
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
