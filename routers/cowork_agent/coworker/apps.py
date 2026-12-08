"""Read-only registered existing apps; independent of agent-made artifacts."""
from fastapi import APIRouter, Depends

from routers.cowork_agent.bff.read_host import require_read_host
from services.coworker import apps

router = APIRouter(dependencies=[Depends(require_read_host)])


@router.get("/api/coworker/apps")
def list_apps() -> dict:
    return {"apps": apps.listing()}
