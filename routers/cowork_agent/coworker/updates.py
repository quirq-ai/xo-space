"""Settings > Updates (``services/coworker/updates``): check the installed
xo-space and xo-coworker against a branch, update both, and follow the
update. Starting one is local and same-origin only; while it runs both
servers restart, so the UI treats failed requests as "restarting"."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from routers.browser_guard import is_local_mutation
from routers.cowork_agent.bff.errors import ForbidExtra, http_error
from routers.cowork_agent.bff.read_host import require_read_host
from services.coworker import updates
from services.errors import ServiceError

router = APIRouter(dependencies=[Depends(require_read_host)])

_Branch = Field(default="main", min_length=1, max_length=200)


class ApplyBody(ForbidExtra):
    space_branch: str = _Branch
    coworker_branch: str = _Branch
    reinstall: bool = False


@router.get("/api/coworker/updates/status")
async def update_status(space_branch: str = Query("main", min_length=1, max_length=200),
                        coworker_branch: str = Query("main", min_length=1, max_length=200)) -> dict:
    """Per repository: the installed branch and commit, the chosen branch's
    latest commit, ``update_available`` and ``branches``; plus
    ``update_available`` for either and ``running``. 502
    ``github_unreachable``."""
    try:
        return await updates.status(space_branch, coworker_branch)
    except ServiceError as exc:
        raise http_error(exc) from exc


@router.post("/api/coworker/updates/apply", status_code=202)
async def update_apply(body: ApplyBody, request: Request) -> dict:
    """Start updating both to these branches (``main`` by default): 202
    ``{run_id}``. ``reinstall`` installs both again even where nothing
    differs. 403 ``not_local``; 409 ``update_running``; 422
    ``unknown_branch``; 502 ``github_unreachable``; 500
    ``update_not_started``."""
    if not is_local_mutation(request):
        raise HTTPException(status_code=403, detail={
            "code": "not_local", "message": "Updates can only be started from this machine's own Space or coworker."})
    try:
        return {"run_id": await updates.apply(body.space_branch, body.coworker_branch, body.reinstall)}
    except ServiceError as exc:
        raise http_error(exc) from exc


@router.get("/api/coworker/updates/runs/latest")
def update_latest_run() -> dict:
    """The newest update's ``{run_id, phase, message, at}``; ``phase`` is
    ``starting``, ``prepare``, ``backend``, ``frontend``, ``ok`` or
    ``failed``. 404 ``no_update_runs``."""
    run = updates.latest_run()
    if run is None:
        raise HTTPException(status_code=404, detail={"code": "no_update_runs", "message": "No update has run yet."})
    return run
