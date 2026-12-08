"""Hold historical sessions outside the local server's active workspace.

The local launcher reuses its state when the owner changes roots. History and
queued input stay stored, but must not start an agent in an earlier workspace.
This preparer runs before worktree creation and runtime attachment.
"""
from __future__ import annotations

from pathlib import Path

from services.cowork_agent import project_layout
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.specs import spec_from_json
from services.cowork_agent.storm.worktrees.trees import thread_of

HOLD_REASON = ("This session belongs to a different or missing workspace folder; "
               "its history and queued input were kept.")


class LocalWorkspaceScope:
    @staticmethod
    def outside(spec: c.SessionSpec, *, role: str, kind: str | None, project: str | None,
                thread_ts: str | None = None) -> bool:
        try:
            root = project_layout.xo_projects_root().resolve()
            cwd = Path(spec.cwd).resolve()
            if not cwd.is_relative_to(root) or any(
                    not Path(folder).resolve().is_relative_to(root) for folder in spec.add_dirs):
                return True
            if role == "workspace-coordinator":
                return cwd != root
            if kind == "project":
                # A new thread's worktree need not exist yet: the following
                # Worktrees preparer creates it. Its project must exist now.
                folder = (root / (project or "")).resolve()
                if (not project or Path(project).name != project or project.startswith(".")
                        or folder == root or not folder.is_relative_to(root) or not folder.is_dir()):
                    return True
                if cwd == folder:
                    return False
                # A nested former workspace must not become an unrelated
                # current project's cwd when the owner later broadens roots.
                return not (role == "thread" and thread_ts
                            and cwd.is_relative_to(folder) and thread_of(cwd) == (folder, thread_ts))
            return not cwd.is_dir()
        except (OSError, RuntimeError, ValueError):
            return True

    async def prepare(self, engine, meta, spec: c.SessionSpec) -> None:
        place = await engine.store.read(lambda conn: conn.execute(
            "SELECT kind, project_name FROM chats WHERE id = ?", (meta.chat_id,)).fetchone())
        kind, project = place if place is not None else (None, None)
        if not self.outside(spec, role=meta.role, kind=kind, project=project, thread_ts=meta.thread_ts):
            return
        # A workspace coordinator can be safely replaced between inputs. Do
        # not pause it: that would suppress the conversation's replacement.
        if meta.role != "workspace-coordinator":
            await engine.pause(meta.id, reason=HOLD_REASON)
        raise c.RuntimeFailure("spec_refused", HOLD_REASON, retryable=False)

    async def hold_existing(self, engine) -> None:
        sessions = await engine.store.read(lambda conn: conn.execute(
            "SELECT s.id, s.role, s.spec, s.paused, c.kind, c.project_name, s.thread_ts "
            "FROM sessions s LEFT JOIN chats c ON c.id = s.chat_id WHERE s.retired_at IS NULL").fetchall())
        for session_id, role, encoded, paused, kind, project, thread_ts in sessions:
            if role == "workspace-coordinator" or paused:
                continue
            if self.outside(spec_from_json(encoded), role=role, kind=kind, project=project, thread_ts=thread_ts):
                await engine.pause(session_id, reason=HOLD_REASON)
