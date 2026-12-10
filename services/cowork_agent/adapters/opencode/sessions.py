from pathlib import Path

from services.cowork_agent.acp.observations import Observations
from services.cowork_agent.adapters import contract as c

from . import history
from .lifecycle.logins import db_path

USES_PROJECT_SESSIONS = True


class _DbObservations(Observations):
    def resolve_native_file(self, meta, session_id):
        try:
            history.page(meta.get("nativeSessionId") or session_id, after=None, limit=1)
        except c.RuntimeFailure as failure:
            if failure.code == "session_not_found":
                return None
            raise
        return db_path()

    def _items(self, session_id, path: Path):
        after = None
        while True:
            page = history.page(session_id, after=after, limit=256)
            yield from page.items
            after = page.next
            if after is None:
                return


observations = _DbObservations(history)
owns_session = observations.owns_session
resolve_native_file = observations.resolve_native_file
get_messages = observations.get_messages
