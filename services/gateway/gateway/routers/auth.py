"""Our own sign-in: anonymous sessions and email + password accounts, with JWT bearer tokens."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Annotated, Any

import psycopg.errors
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sherlock_core import config
from sherlock_core.store import Store, get_store

from gateway.auth import (
    CurrentPrincipal,
    OptionalPrincipal,
    Principal,
    invalidate_user,
    issue_token,
    require_signing,
)
from gateway.passwords import check_password_rules, hash_password, verify_password
from gateway.visitors import Origin, get_origin

log = logging.getLogger("sherlock.gateway.auth")
router = APIRouter(prefix="/auth", tags=["auth"])

ANON_PER_ORIGIN = (600, 20)          # (window seconds, limit)
REGISTER_PER_ORIGIN = (3600, 10)
LOGIN_PER_EMAIL = (600, 10)
LOGIN_PER_ORIGIN = (600, 30)
BAD_LOGIN = "Wrong email or password."
EMAIL_TAKEN = "An account with this email already exists."
BAD_EMAIL = "Enter a valid email address."
ADMIN_ON_SERVER = "This account is created on the server."
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

StoreDep = Annotated[Store, Depends(get_store)]
OriginDep = Annotated[Origin, Depends(get_origin)]


class Credentials(BaseModel):
    email: str
    password: str


def user_json(user: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(user["id"]), "anonymous": bool(user.get("is_anonymous")), "email": user.get("email")}


def valid_email(raw: str) -> str | None:
    email = raw.strip().lower()
    return email if _EMAIL.match(email) and len(email) <= 254 else None


def _limit(store: Store, key: str, rule: tuple[int, int], message: str) -> None:
    window, limit = rule
    if not store.hit_rate_limit(key, window, limit):
        raise HTTPException(429, message, headers={"Retry-After": str(window)})


def _session(user: dict[str, Any]) -> dict[str, Any]:
    return {"token": issue_token(user), "user": user_json(user)}


@router.post("/anonymous", status_code=201)
async def anonymous(store: StoreDep, origin: OriginDep):
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"auth:anon:{origin.ip_hash}", ANON_PER_ORIGIN,
                                "Too many new sessions from this network. Try again in a few minutes.")
    require_signing()          # 503 before a user row is created
    user = await asyncio.to_thread(store.create_user, anonymous=True)
    return _session(user)


@router.get("/me")
async def me(principal: CurrentPrincipal):
    return {"id": principal.user_id, "anonymous": principal.is_anonymous, "email": principal.email}


def _register(store: Store, email: str, password_hash: str, caller: Principal | None) -> dict[str, Any]:
    if store.get_user_by_email(email):
        raise HTTPException(409, EMAIL_TAKEN)
    try:
        anon = store.get_user(caller.user_id) if caller and caller.is_anonymous else None
        if anon and anon.get("is_anonymous"):          # the guest becomes the account; its cases stay
            user = store.update_user(str(anon["id"]), {"email": email, "password_hash": password_hash,
                                                       "is_anonymous": False})
            if user is None:
                raise HTTPException(401, "invalid or expired session")
            invalidate_user(str(user["id"]))
            return user
        return store.create_user(email=email, anonymous=False, password_hash=password_hash)
    except (ValueError, psycopg.errors.UniqueViolation):      # lost a race for the same address
        raise HTTPException(409, EMAIL_TAKEN) from None


@router.post("/register", status_code=201)
async def register(body: Credentials, principal: OptionalPrincipal, store: StoreDep, origin: OriginDep):
    email = valid_email(body.email)
    if email is None:
        raise HTTPException(400, BAD_EMAIL)
    problem = check_password_rules(body.password)
    if problem:
        raise HTTPException(400, problem)
    if email in config.ADMIN_EMAILS:
        raise HTTPException(403, ADMIN_ON_SERVER)
    require_signing()
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"auth:register:{origin.ip_hash}", REGISTER_PER_ORIGIN,
                                "Too many accounts were created from this network. Try again later.")
    password_hash = await asyncio.to_thread(hash_password, body.password)
    user = await asyncio.to_thread(_register, store, email, password_hash, principal)
    return _session(user)


def _login(store: Store, email: str, password: str, caller: Principal | None) -> dict[str, Any]:
    user = store.get_user_by_email(email)
    ok = verify_password(user.get("password_hash") if user else None, password)
    if not (ok and user):
        raise HTTPException(401, BAD_LOGIN)
    if caller and caller.is_anonymous and caller.user_id != str(user["id"]):
        store.reassign_cases(caller.user_id, str(user["id"]))
    return user


@router.post("/login")
async def login(body: Credentials, principal: OptionalPrincipal, store: StoreDep, origin: OriginDep):
    email = body.email.strip().lower()
    require_signing()
    await asyncio.to_thread(_limit, store, f"auth:login:{email}", LOGIN_PER_EMAIL,
                            "Too many sign-in attempts for this address. Try again in a few minutes.")
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"auth:login-origin:{origin.ip_hash}", LOGIN_PER_ORIGIN,
                                "Too many sign-in attempts from this network. Try again in a few minutes.")
    user = await asyncio.to_thread(_login, store, email, body.password, principal)
    return _session(user)


@router.post("/logout", status_code=204, response_class=Response, response_model=None)
async def logout():
    """Tokens are stateless: the client just forgets its token."""
    return Response(status_code=204)
