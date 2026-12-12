"""Bearer-token auth: a signed JWT resolves to a `Principal`.

Tokens are stateless (HS256, signed with `JWT_SECRET`) with the claims `sub` (user id), `anon`,
`email`, `iat` and `exp`. Verification checks the signature and expiry, then loads the user (cached
for 60 s) so a deleted user is refused; the Principal comes from that user row, not from the claims.
Logout is client-side. Tests override `get_token_verifier`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
from fastapi import Depends, Header, HTTPException, Request
from sherlock_core import config
from sherlock_core.store import get_store

from gateway.visitors import client_origin, touch_visitor

log = logging.getLogger("sherlock.gateway.auth")

ALGORITHM = "HS256"
CACHE_TTL_S = 60.0
CACHE_MAX = 2000
NOT_CONFIGURED = "Sign-in is not configured on this server (JWT_SECRET is missing)."


@dataclass(frozen=True)
class Principal:
    user_id: str
    is_anonymous: bool = False
    email: str | None = None          # the account's email (None for anonymous sessions)


TokenVerifier = Callable[[str], Awaitable[Principal | None]]

_cache: dict[str, tuple[float, Principal]] = {}      # user id -> (valid until, principal)


def require_signing() -> None:
    """503 when JWT_SECRET is not set (no token can be issued)."""
    if not config.JWT_SECRET:
        raise HTTPException(503, NOT_CONFIGURED)


def issue_token(user: dict[str, Any]) -> str:
    """A signed token for `user` (a users row). 503 when JWT_SECRET is not set."""
    require_signing()
    anonymous = bool(user.get("is_anonymous"))
    now = datetime.now(UTC)
    days = config.SESSION_DAYS_ANON if anonymous else config.SESSION_DAYS_USER
    claims = {"sub": str(user["id"]), "anon": anonymous, "email": user.get("email"),
              "iat": now, "exp": now + timedelta(days=days)}
    return jwt.encode(claims, config.JWT_SECRET, algorithm=ALGORITHM)


def invalidate_user(user_id: str) -> None:
    """Forget a cached user (their account changed)."""
    _cache.pop(user_id, None)


def _principal(user: dict[str, Any]) -> Principal:
    anonymous = bool(user.get("is_anonymous"))
    email = (user.get("email") or "").strip() or None
    return Principal(user_id=str(user["id"]), is_anonymous=anonymous, email=None if anonymous else email)


def _decode(token: str) -> str | None:
    if not config.JWT_SECRET:
        return None
    try:
        claims = jwt.decode(token, config.JWT_SECRET, algorithms=[ALGORITHM], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        return None
    sub = claims.get("sub")
    return sub if isinstance(sub, str) and sub else None


def _load(user_id: str) -> Principal | None:
    user = get_store().get_user(user_id)
    return _principal(user) if user else None


async def verify_session_token(token: str) -> Principal | None:
    user_id = _decode(token)
    if user_id is None:
        return None
    now = time.monotonic()
    hit = _cache.get(user_id)
    if hit and hit[0] > now:
        return hit[1]
    principal = await asyncio.to_thread(_load, user_id)
    if principal is not None:
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[user_id] = (now + CACHE_TTL_S, principal)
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
