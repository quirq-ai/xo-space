"""A runtime's local model servers, from its optional ``model_servers`` capability."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from routers.browser_guard import origin_allowed
from routers.cowork_agent.bff.errors import ForbidExtra, http_error
from routers.cowork_agent.runtimes.lifecycle import _runtime
from services.cowork_agent.adapters.loader import try_load_capability
from services.errors import ServiceError



class _NoEcho(APIRoute):
    # A 422 names what is wrong, never the submitted value: a key must not come back in an answer.
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def answer(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                kept = [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in exc.errors()]
                raise RequestValidationError(kept) from None
        return answer


router = APIRouter(tags=["runtime-model-servers"], route_class=_NoEcho)
BASE = "/api/chat/runtimes/{name}/model-servers"


class Address(ForbidExtra):
    base_url: str
    key: str | None = None


class Try(Address):
    model: str


class Save(Address):
    models: list[str] | None = None


def _guard(request: Request) -> None:
    if request.method in ("POST", "PUT") and request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail={"code": "json_required", "message": "Send an application/json request."})
    if not origin_allowed(request):
        raise HTTPException(status_code=403, detail={"code": "same_origin_required", "message": "Manage local models from this Space's own pages."})


def _capability(name: str):
    rt = _runtime(name)
    mod = try_load_capability("model_servers", agent=name)
    if mod is None:
        raise HTTPException(status_code=404, detail={"code": "no_model_servers", "message": f"{rt.spec.title} doesn't use local model servers."})
    return mod


async def _answer(call):
    try:
        return await call
    except ServiceError as exc:
        raise http_error(exc) from None


@router.get(BASE)
async def list_servers(name: str):
    mod = _capability(name)

    async def listing():
        return {"servers": await asyncio.to_thread(mod.saved), "found": await mod.detect()}
    return await _answer(listing())


@router.post(BASE + "/check", dependencies=[Depends(_guard)])
async def check(name: str, body: Address):
    return await _answer(_capability(name).check(body.base_url, body.key))


@router.post(BASE + "/try", dependencies=[Depends(_guard)])
async def try_model(name: str, body: Try):
    return await _answer(_capability(name).try_model(body.base_url, body.key, body.model))


@router.put(BASE + "/{server}", dependencies=[Depends(_guard)])
async def save(name: str, server: str, body: Save):
    return await _answer(_capability(name).save(server, body.base_url, body.key, body.models))


@router.delete(BASE + "/{server}", dependencies=[Depends(_guard)])
async def remove(name: str, server: str):
    return await _answer(asyncio.to_thread(_capability(name).remove, server))
