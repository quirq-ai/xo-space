"""Read live usage from its existing collectors without scanning transcripts."""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from services.advisory import Account, Advisory
    from services.advisory.advisory import Listener


class LiveUsage:
    def __init__(self, advisory: Advisory) -> None:
        self._advisory = advisory

    def account(self, agent: str, account: str | None) -> Account | None:
        """Published account limits with their original timestamps and expiry."""
        return self._advisory.snapshot().account(agent, account)

    def request_account_read(self, agent: str) -> None:
        self._advisory.request_read(agent)

    def on_change(self, listener: Listener) -> Callable[[], None]:
        """Subscribe to published snapshots and their changed account IDs."""
        return self._advisory.on_change(listener)
