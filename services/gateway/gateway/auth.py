"""Bearer-token auth: an opaque session token resolves to a `Principal`.

Sessions are rows in `auth_sessions`; only the sha256 of the token is stored. Lookups go through a
short in-process cache (60 s), and logging out drops the cache entry at once. Tests override
`get_token_verifier`.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from sherlock_core.store import get_store

from gateway.visitors import client_origin, touch_visitor

log = logging.getLogger("sherlock.gateway.auth")

CACHE_TTL_S = 60.0
CACHE_MAX = 2000
TOUCH_EVERY_S = 600.0     # `last_used_at` is refreshed at most this often per session


@dataclass(frozen=True)
class Principal:
    user_id: str
    is_anonymous: bool = False
    email: str | None = None          # the account's email (None for anonymous sessions)
    email_verified: bool = False      # the email was confirmed through a magic link


TokenVerifier = Callable[[str], Awaitable[Principal | None]]

_cache: dict[str, tuple[float, Principal]] = {}
_touched: dict[str, float] = {}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def invalidate_token(token_hash: str) -> None:
    """Forget a cached session (logout)."""
    _cache.pop(token_hash, None)
    _touched.pop(token_hash, None)


def _lookup(token_hash: str) -> Principal | None:
    """Blocking store lookup. None when the session does not exist or has expired."""
    store = get_store()
    row = store.get_auth_session(token_hash)
    if row is None:
        return None
    now = time.monotonic()
    if now - _touched.get(token_hash, -TOUCH_EVERY_S) >= TOUCH_EVERY_S:
        if len(_touched) >= CACHE_MAX:
            _touched.clear()
        _touched[token_hash] = now
        try:
            store.touch_auth_session(token_hash)
        except Exception as e:
            log.warning("session touch failed: %s", type(e).__name__)
    email = (row.get("email") or "").strip() or None
    return Principal(user_id=str(row["user_id"]), is_anonymous=bool(row.get("is_anonymous")), email=email,
                     email_verified=bool(email and row.get("email_verified_at")))


async def verify_session_token(token: str) -> Principal | None:
    key = hash_token(token)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    principal = await asyncio.to_thread(_lookup, key)
    if principal is not None:
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[key] = (now + CACHE_TTL_S, principal)
    return principal


def get_token_verifier() -> TokenVerifier:
    return verify_session_token


async def get_principal(
    request: Request,
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    principal = await verifier(token)
    if principal is None:
        raise HTTPException(401, "invalid or expired session", headers={"WWW-Authenticate": "Bearer"})
    request.state.principal = principal
    await touch_visitor(principal, client_origin(request))
    return principal


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


async def optional_principal(
    request: Request,
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
    authorization: Annotated[str | None, Header()] = None,
) -> Principal | None:
    """The caller when a valid Bearer token is present, else None (never raises)."""
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    principal = await verifier(token)
    if principal is not None:
        request.state.principal = principal
    return principal


OptionalPrincipal = Annotated[Principal | None, Depends(optional_principal)]
