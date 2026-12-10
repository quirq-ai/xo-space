"""OpenCode's local-model routes: find, check, try, save and remove a local server."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter

from routers.cowork_agent.bff.errors import ForbidExtra, http_error
from services.cowork_agent.adapters.opencode import model_servers as servers

router = APIRouter(prefix="/api/agents/opencode/local-models")


class Address(ForbidExtra):
    base_url: str
    key: str | None = None


class Try(Address):
    model: str


class Save(Address):
    models: list[str] | None = None


async def _answer(call):
    try:
        return await call
    except servers.ModelServerError as exc:
        raise http_error(exc) from None


@router.get("")
async def list_servers():
    return {"servers": servers.saved(), "found": await servers.detect()}


@router.post("/check")
async def check(body: Address):
    return await _answer(servers.check(body.base_url, body.key))


@router.post("/try")
async def try_model(body: Try):
    return await _answer(servers.try_model(body.base_url, body.key, body.model))


@router.put("/{name}")
async def save(name: str, body: Save):
    return await _answer(servers.save(name, body.base_url, body.key, body.models))


@router.delete("/{name}")
async def remove(name: str):
    return await _answer(asyncio.to_thread(servers.remove, name))
