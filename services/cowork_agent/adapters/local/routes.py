"""Local provider settings, mounted only when this adapter is active."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from routers.browser_guard import origin_allowed
from services.cowork_agent.adapters.local import config

router = APIRouter()


async def _body(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Send an application/json request.")
    if not origin_allowed(request):
        raise HTTPException(status_code=403, detail="Manage local models from this Space's own pages.")
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON body.") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Settings must be a JSON object.")
    return body


@router.get("/api/chat/local-model")
async def get_local_model() -> dict:
    try:
        return await config.discover()
    except config.LocalModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.put("/api/chat/local-model")
async def put_local_model(request: Request) -> dict:
    body = await _body(request)
    try:
        return await config.save_config(body)
    except config.LocalModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/api/chat/local-model/test")
async def test_local_model(request: Request) -> dict:
    body = await _body(request)
    try:
        return await config.test_config(body)
    except config.LocalModelConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
