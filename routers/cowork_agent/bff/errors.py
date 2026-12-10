"""HTTP glue for Space BFF routes: ServiceError to HTTPException/response, and ForbidExtra (unknown key = 422)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN

from services.errors import ServiceError
from services.project_files.address import FileRefused


# an effort id is the CLI's own word, so only its shape is checked here; the catalog decides if it is offered
EffortId = Annotated[str, Field(max_length=EFFORT_ID_MAX, pattern=EFFORT_ID_PATTERN)]


def http_error(exc: ServiceError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})


def refused_response(exc: ServiceError) -> JSONResponse:
    """The ``{"detail": {code, message, ...}}`` response for a ServiceError, plus a FileRefused's extras."""
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if isinstance(exc, FileRefused):
        detail.update(exc.extra)
    return JSONResponse(status_code=exc.status, content={"detail": detail})


class ForbidExtra(BaseModel):
    model_config = ConfigDict(extra="forbid")
