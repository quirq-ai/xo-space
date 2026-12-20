"""POST /api/coworker/voice/session: a single-use secret for one voice call
(``services/coworker/voice``). The browser opens the gateway's realtime
WebSocket with it; the XO API key it was made with stays in Space."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from routers.browser_guard import origin_allowed
from routers.cowork_agent.bff.errors import http_error
from routers.cowork_agent.bff.read_host import require_read_host
from services.coworker import voice
from services.errors import ServiceError

router = APIRouter(dependencies=[Depends(require_read_host)])


@router.post("/api/coworker/voice/session")
async def voice_session(request: Request) -> JSONResponse:
    """200 ``{url, client_secret, expires_at}``. 403 ``not_same_origin`` /
    ``voice_key_refused``; 401 ``voice_not_signed_in``; 503
    ``voice_not_configured``; 429 ``voice_busy``; 502 ``voice_unreachable`` /
    ``voice_failed``."""
    if not origin_allowed(request):
        raise HTTPException(status_code=403, detail={
            "code": "not_same_origin", "message": "Voice sessions start only from this Space's own pages."})
    try:
        session = await voice.mint_session()
    except ServiceError as exc:
        raise http_error(exc) from exc
    return JSONResponse(session, headers={"Cache-Control": "no-store"})
