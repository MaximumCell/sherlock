"""`GET /events`: a Server-Sent Events stream of row changes (the web reads it with fetch, so the
session token travels in the Authorization header)."""
from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sherlock_core.store import Store, get_store

from gateway.auth import CurrentPrincipal
from gateway.realtime import Broker, sse_stream
from gateway.service import is_uuid

router = APIRouter(tags=["events"])
StoreDep = Annotated[Store, Depends(get_store)]


def get_broker(request: Request) -> Broker:
    broker = getattr(request.app.state, "broker", None)
    if broker is None:
        raise HTTPException(503, "Live updates are not available on this server.")
    return broker


BrokerDep = Annotated[Broker, Depends(get_broker)]


@router.get("/events")
async def events(request: Request, principal: CurrentPrincipal, store: StoreDep, broker: BrokerDep,
                 case_id: Annotated[str | None, Query()] = None,
                 scope: Annotated[Literal["list"] | None, Query()] = None):
    if case_id is not None:
        if not is_uuid(case_id) or not await asyncio.to_thread(store.can_read_case, case_id, principal.user_id):
            raise HTTPException(404, "case not found")
        sub = broker.subscribe(principal.user_id, case_id)
    elif scope == "list":
        sub = broker.subscribe(principal.user_id, None)
    else:
        raise HTTPException(400, "pass case_id=<id> or scope=list")
    return StreamingResponse(
        sse_stream(broker, sub, request.is_disconnected), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"})
