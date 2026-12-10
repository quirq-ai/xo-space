from pathlib import Path

from services.cowork_agent.acp.observations import Observations

from . import history
from .lifecycle.logins import db_path

USES_PROJECT_SESSIONS = True


class _DbObservations(Observations):
    def resolve_native_file(self, meta, session_id):
        return db_path() if history.exists(meta.get("nativeSessionId") or session_id) else None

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
