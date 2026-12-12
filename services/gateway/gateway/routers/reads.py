"""Read routes for the browser (it no longer talks to the database). A case is readable when the
caller owns it or it is a demo case; anything else answers 404 exactly like a missing case."""
from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sherlock_core.store import Store, get_store

from gateway.auth import CurrentPrincipal
from gateway.service import is_uuid

router = APIRouter(tags=["reads"])
Row = dict[str, Any]
StoreDep = Annotated[Store, Depends(get_store)]


def readable_case(store: Store, case_id: str, user_id: str) -> Row:
    if not is_uuid(case_id) or not store.can_read_case(case_id, user_id):
        raise HTTPException(404, "case not found")
    case = store.get_case(case_id)
    if case is None:
        raise HTTPException(404, "case not found")
    return case


@router.get("/cases")
async def list_cases(principal: CurrentPrincipal, store: StoreDep):
    return await asyncio.to_thread(store.list_case_summaries, principal.user_id, 200)


@router.get("/cases/{case_id}")
async def get_case(case_id: str, principal: CurrentPrincipal, store: StoreDep):
    return await asyncio.to_thread(readable_case, store, case_id, principal.user_id)


def _per_case(name: str, load, *, reverse: bool = False):
    async def route(case_id: str, principal: CurrentPrincipal, store: StoreDep) -> list[Row]:
        def run() -> list[Row]:
            readable_case(store, case_id, principal.user_id)
            rows = load(store, case_id)
            return rows[::-1] if reverse else rows
        return await asyncio.to_thread(run)

    route.__name__ = f"list_{name}"
    router.get(f"/cases/{{case_id}}/{name}")(route)


# The stores return findings and entities oldest first; the API returns newest first.
_per_case("findings", lambda s, c: s.list_findings(c), reverse=True)
_per_case("correlations", lambda s, c: s.list_correlations(c))
_per_case("jobs", lambda s, c: s.list_jobs(c))
_per_case("entities", lambda s, c: s.list_entities(c), reverse=True)


@router.get("/audit")
async def list_audit(principal: CurrentPrincipal, store: StoreDep,
                     case_id: Annotated[str | None, Query()] = None):
    if case_id is not None and not is_uuid(case_id):
        raise HTTPException(404, "case not found")
    return await asyncio.to_thread(store.list_audit_for_user, principal.user_id, case_id, 500)
