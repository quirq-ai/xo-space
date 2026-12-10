"""XO's own review of a call, for the calls `auto_reviewed` lets run without asking the person."""

from __future__ import annotations

from datetime import datetime, timezone

from services.cowork_agent.adapters import contract as c


def runs_unasked(req: c.PermissionRequest, *, cwd: str, session_id: str) -> bool:
    from services.cowork_agent.storm.engine.places import policy_view
    from services.cowork_agent.storm.review.paths import declared_project_config_paths
    from services.cowork_agent.storm.review.policy import Action, PolicyContext, assess
    from services.cowork_agent.storm.review.tiers import Tier
    from services.timestamps import iso

    places, ref = policy_view(session_id=session_id, role="thread", preset="thread", cwd=cwd, thread_ts=None,
                              project_pid=None, project_config_paths=declared_project_config_paths())
    found = assess(Action.from_request(req, ref), PolicyContext(places=places, now=iso(datetime.now(timezone.utc))))
    return (found.tier < Tier.DESTRUCTIVE and not found.refused and not found.unverifiable and not found.protected
            and not any(part.secret_read for part in found.parts))
