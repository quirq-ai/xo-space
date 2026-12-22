"""Pin the usage dashboard's "today" for a test.

The dashboard counts its window back from today (``{"days": N}``, the only
window its routes send), so a test whose fixture records sit on fixed dates
freezes today beside them instead of hoping the real calendar still covers
them.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from unittest import mock

from services.cowork_agent.adapters import usage_common
from services.telemetry import query


@contextmanager
def frozen_today(stamp: str):
    """Today is ``stamp`` (an ISO time, UTC) for the window code."""
    fixed = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.astimezone().replace(tzinfo=None)

    with ExitStack() as stack:
        for module in (usage_common, query):
            stack.enter_context(mock.patch.object(module, "datetime", Frozen))
        yield
