import inspect
from typing import get_args

from services.cowork_agent.adapters import contract


def test_modes():
    assert set(get_args(contract.PermissionMode)) == {"ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"}
    assert contract.REVIEWED_BY_HOST == {"ask", "accept_edits", "plan", "deny_unasked"}
    assert contract.CONTRACT_VERSION == "1.4"


def test_update_takes_no_mode():
    assert "permission_mode" not in inspect.signature(contract.Session.update).parameters
