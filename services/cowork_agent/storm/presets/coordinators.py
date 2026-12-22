"""The workspace and project coordinators (design ch 10 §4.2, §4.3).

A coordinator works in the real folder (§0.26): the projects root, or its
project's folder.

A project coordinator is read-only on every runtime: orchestration
``coordinator``, mode ``deny_unasked``, the read tools plus comms. Each
runtime delivers that its own way (ch 10 §4.3's table); this module only
states the intent.

The workspace coordinator runs the Space (the owner's choice of 12-18): it
answers the owner itself, organizes the workspace folder and directs the
work in every project. So it works as a thread does: every tool its CLI
offers (files, shell, the web), in a thread's permission mode (``auto``: the
CLI's own check decides), with no orchestration of the CLI's own, the same
on every runtime. Its comms server is still the only one XO adds.

``shell:git status`` (ch 10 §4.3) is not in a project coordinator's allow
list: claude's allow list for coordinators is exactly ch 02 §3.4's read set
(§0.92), and on every runtime a coordinator's other read-only commands reach
XO's read-only check, which allows ``git status`` by its default rules.
"""

from __future__ import annotations

from services.cowork_agent.adapters.contract import FeatureList, PermissionPolicy, SessionSpec, ToolPolicy
from services.cowork_agent.storm.presets.common import (
    SHARED,
    PresetContext,
    PresetRefused,
    PresetResult,
    ROLES,
    intended_effort,
    fingerprint,
    role_prompt,
    thread_mode,
)

#: What a coordinator runs unasked: reading, and talking through comms.
READ_SET = ("read", "search", "list", "shell:git log", "shell:git show", "shell:ls")
#: What a coordinator never does, whatever a runtime's tool set holds.
DENY = ("edit", "create", "delete", "web_fetch", "web_search", "worktree", "schedule")
#: Each runtime must enforce these by its CLI or by XO, never by the prompt (ch 10 §9).
REQUIRES = ("orchestration", "tools.deny", "permissions.mode")
#: A coordinator thinks little and delegates (PoC coordinator.json, D49).
EFFORT = "low"
#: The workspace coordinator answers the owner and runs the work across projects: more thought.
#: A chat's own setting still wins.
EFFORTS = {"workspace_coordinator": "medium"}
#: What the workspace coordinator needs a runtime to enforce: a thread's.
WORKSPACE_REQUIRES = ("mcp_servers",)


def build(ctx: PresetContext, features: FeatureList) -> PresetResult:
    if ctx.comms is None:
        raise PresetRefused("comms_required", "A coordinator speaks only through xo_comms; build it with its comms "
                                              "server.")
    if ctx.preset == "workspace_coordinator":
        return _workspace(ctx)
    spec = SessionSpec(
        cwd=ctx.cwd,
        model=ctx.intelligence.model,
        effort=intended_effort(ctx.intelligence, EFFORTS.get(ctx.preset, EFFORT)),
        system_prompt=role_prompt(ctx.preset),
        tools=ToolPolicy(preset="read_only", allow=(*READ_SET, f"mcp:{ctx.comms.name}/*"), deny=DENY),
        permissions=PermissionPolicy(mode="deny_unasked"),
        orchestration="coordinator",
        replaced_when_full=True,
        mcp_servers=(ctx.comms,),
        **SHARED,
    )
    return PresetResult(spec=spec, role=ROLES[ctx.preset], requires=REQUIRES, fingerprint=fingerprint(spec))


def _workspace(ctx: PresetContext) -> PresetResult:
    """The workspace coordinator: a thread's tools and mode, its own prompt and effort."""
    spec = SessionSpec(
        cwd=ctx.cwd,
        model=ctx.intelligence.model,
        effort=intended_effort(ctx.intelligence, EFFORTS["workspace_coordinator"]),
        system_prompt=role_prompt(ctx.preset),
        tools=ToolPolicy(preset="standard"),
        permissions=PermissionPolicy(mode=thread_mode(ctx.permissions)),
        orchestration="none",
        replaced_when_full=True,
        mcp_servers=(ctx.comms,),
        **SHARED,
    )
    return PresetResult(spec=spec, role=ROLES[ctx.preset], requires=WORKSPACE_REQUIRES,
                        fingerprint=fingerprint(spec))
