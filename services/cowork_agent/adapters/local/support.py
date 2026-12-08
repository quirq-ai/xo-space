"""Pure declarations for the bounded HTTP runtime; unsupported work is refused."""
from services.cowork_agent.adapters import contract as c

MODES = ("ask", "accept_edits", "plan", "deny_unasked")


def check(spec: c.SessionSpec) -> c.SupportReport:
    items = [c.SupportItem(feature=key, support="native", mechanism="local runtime", enforced_by="host")
             for key in ("cwd", "model", "system_prompt", "tools.preset", "tools.deny", "tools.allow",
                         "tools.ask", "permissions.mode", "orchestration", "mcp_servers", "host_tools",
                         "isolation", "resume", "persist")]
    unsupported = []
    if spec.permissions.mode not in MODES:
        unsupported.append(("permissions.mode", "choose ask, accept_edits, plan or deny_unasked"))
    if any(s.transport != "http" for s in spec.mcp_servers):
        unsupported.append(("mcp_servers", "only HTTP MCP servers are supported"))
    if spec.fork or spec.fork_at:
        unsupported.append(("fork", "forking transcripts is not supported"))
    if spec.agents:
        unsupported.append(("agents", "subagents are not supported"))
    if spec.permissions.network is False:
        unsupported.append(("permissions.network", "the runtime needs loopback HTTP access"))
    if spec.effort:
        unsupported.append(("effort", "this runtime does not expose reasoning effort"))
    if spec.output_schema and (spec.tools.preset != "none" or spec.mcp_servers or spec.host_tools):
        unsupported.append(("output_schema", "structured output requires a tool-free session"))
    for key, note in unsupported:
        items.append(c.SupportItem(feature=key, support="refused", mechanism="unavailable",
                                   enforced_by="host", note=note))
    report = c.SupportReport(items=tuple(items))
    if unsupported:
        raise c.SpecRefused("Local model: " + "; ".join(note for _, note in unsupported), report)
    return report


def features() -> c.FeatureList:
    native = {key: c.FeatureSupport(support="native") for key in
              ("cwd", "add_dirs", "model", "system_prompt", "tools", "tools.deny", "orchestration",
               "mcp_servers", "host_tools", "isolation", "resume", "persist", "output_schema",
               "runs_detail", "strict", "models", "usage", "update.model", "update.permission_mode")}
    native.update({key: c.FeatureSupport(support="unsupported") for key in
                   ("effort", "agents", "fork", "fork_at", "thinking", "permissions.auto", "usage_read",
                    "runs.list", "runs.read", "runs.stop", "runs.message", "input.images", "oneshot",
                    "context.replace_at", "update.effort", "shell", "web_fetch", "web_search")})
    native.update({"permissions": c.FeatureSupport(support="native"),
                   "permissions.mode": c.FeatureSupport(support="native", values=MODES),
                   "permissions.sandbox": c.FeatureSupport(support="native", values=("read_only", "workspace_write"),
                                                           note="File paths are bounded to the session folders; no shell"),
                   "send_while_running": c.FeatureSupport(support="emulated", behaviour="queued",
                                                          note="XO queues the next input; active HTTP requests cannot steer"),
                   "interrupt": c.FeatureSupport(support="native", behaviour="stops_runs"),
                   "project_config_paths": c.FeatureSupport(values=()),
                   "main_checkout_config_paths": c.FeatureSupport(values=()),
                   "auth_env": c.FeatureSupport(values=("XO_LOCAL_API_KEY",))})
    return c.FeatureList(agent="local", cli_version="OpenAI-compatible HTTP", contract_version=c.CONTRACT_VERSION,
                         features=native)
