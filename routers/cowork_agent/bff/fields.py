"""Request fields the BFF routes share."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN

# an effort id is the CLI's own word, so only its shape is checked here (contract.effort_id_ok's rule); the catalog decides if it is offered
EffortId = Annotated[str, Field(max_length=EFFORT_ID_MAX, pattern=EFFORT_ID_PATTERN)]
