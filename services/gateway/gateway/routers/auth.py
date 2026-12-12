"""Our own sign-in: anonymous sessions and email magic links. Tokens are opaque; only sha256 is stored."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Response
from pydantic import BaseModel
from sherlock_core import config
from sherlock_core.store import Store, get_store

from gateway.auth import CurrentPrincipal, OptionalPrincipal, hash_token, invalidate_token
from gateway.mailer import send_magic_link
from gateway.visitors import Origin, get_origin

log = logging.getLogger("sherlock.gateway.auth")
router = APIRouter(prefix="/auth", tags=["auth"])

LOCAL_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")
ANON_PER_ORIGIN = (600, 20)          # (window seconds, limit)
EMAIL_PER_ADDRESS = (3600, 5)
EMAIL_PER_ORIGIN = (3600, 20)
INVALID_LINK = "This sign-in link has expired or was already used."
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

StoreDep = Annotated[Store, Depends(get_store)]
OriginDep = Annotated[Origin, Depends(get_origin)]


class EmailBody(BaseModel):
    email: str
    redirect_to: str


class VerifyBody(BaseModel):
    login_token: str


def allowed_origins() -> list[str]:
    return list(dict.fromkeys([o.rstrip("/") for o in config.FRONTEND_ORIGINS] + list(LOCAL_ORIGINS)))


def redirect_allowed(url: str) -> bool:
    """The URL is an allowed origin or lives under one (the boundary is checked, so
    `https://app.example.evil.com` does not pass for `https://app.example`)."""
    url = (url or "").strip()
    return any(url == o or (url.startswith(o) and url[len(o)] in "/?#") for o in allowed_origins())


def magic_link(redirect_to: str, token: str) -> str:
    base, hash_, fragment = redirect_to.strip().partition("#")
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}login_token={quote(token)}{hash_}{fragment}"


def user_json(user: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(user["id"]), "anonymous": bool(user.get("is_anonymous")), "email": user.get("email")}


def _new_session(store: Store, user: dict[str, Any]) -> str:
    days = config.SESSION_DAYS_ANON if user.get("is_anonymous") else config.SESSION_DAYS_USER
    token = secrets.token_urlsafe(32)
    store.create_auth_session(str(user["id"]), hash_token(token), datetime.now(UTC) + timedelta(days=days))
    return token


def _limit(store: Store, key: str, rule: tuple[int, int], message: str) -> None:
    window, limit = rule
    if not store.hit_rate_limit(key, window, limit):
        raise HTTPException(429, message, headers={"Retry-After": str(window)})


@router.post("/anonymous", status_code=201)
async def anonymous(store: StoreDep, origin: OriginDep):
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"auth:anon:{origin.ip_hash}", ANON_PER_ORIGIN,
                                "Too many new sessions from this network. Try again in a few minutes.")
    user = await asyncio.to_thread(store.create_user, anonymous=True)
    token = await asyncio.to_thread(_new_session, store, user)
    return {"token": token, "user": user_json(user)}


@router.get("/me")
async def me(principal: CurrentPrincipal):
    return {"id": principal.user_id, "anonymous": principal.is_anonymous, "email": principal.email}


@router.post("/email", status_code=202)
async def email_link(body: EmailBody, principal: OptionalPrincipal, store: StoreDep, origin: OriginDep,
                     background: BackgroundTasks):
    email = body.email.strip().lower()
    if not _EMAIL.match(email) or len(email) > 254:
        raise HTTPException(400, "Enter a valid email address.")
    if not redirect_allowed(body.redirect_to):
        raise HTTPException(400, "redirect_to is not an allowed address.")
    await asyncio.to_thread(_limit, store, f"auth:email:{email}", EMAIL_PER_ADDRESS,
                            "Too many sign-in links were requested for this address. Try again later.")
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"auth:email-origin:{origin.ip_hash}", EMAIL_PER_ORIGIN,
                                "Too many sign-in links were requested from this network. Try again later.")
    token = secrets.token_urlsafe(32)
    upgrade = principal.user_id if principal and principal.is_anonymous else None
    expires = datetime.now(UTC) + timedelta(minutes=config.LOGIN_TOKEN_MINUTES)
    await asyncio.to_thread(store.create_login_token, hash_token(token), email, upgrade, expires)
    background.add_task(send_magic_link, email, magic_link(body.redirect_to, token))
    return {"sent": True}


def _resolve(store: Store, row: dict[str, Any]) -> dict[str, Any]:
    """The user a consumed login token signs in (see docs/PLAN-single-service.md, POST /auth/verify)."""
    email = row["email"]
    upgrade_id = str(row["upgrade_user_id"]) if row.get("upgrade_user_id") else None
    verified = datetime.now(UTC).isoformat()
    existing = store.get_user_by_email(email)
    if existing:
        if upgrade_id and upgrade_id != str(existing["id"]):
            store.reassign_cases(upgrade_id, str(existing["id"]))
        if not existing.get("email_verified_at") or existing.get("is_anonymous"):
            existing = store.update_user(str(existing["id"]), {"email_verified_at": verified,
                                                               "is_anonymous": False}) or existing
        return existing
    anon = store.get_user(upgrade_id) if upgrade_id else None
    if anon and anon.get("is_anonymous"):
        return store.update_user(str(anon["id"]), {"email": email, "is_anonymous": False,
                                                   "email_verified_at": verified}) or anon
    user = store.create_user(email=email, anonymous=False)
    return store.update_user(str(user["id"]), {"email_verified_at": verified}) or user


def _verify(store: Store, login_token: str) -> dict[str, Any]:
    row = store.consume_login_token(hash_token(login_token.strip()))
    if row is None:
        raise HTTPException(400, INVALID_LINK)
    user = _resolve(store, row)
    return {"token": _new_session(store, user), "user": user_json(user)}


@router.post("/verify")
async def verify(body: VerifyBody, store: StoreDep):
    return await asyncio.to_thread(_verify, store, body.login_token)


@router.post("/logout", status_code=204, response_class=Response, response_model=None)
async def logout(store: StoreDep, authorization: Annotated[str | None, Header()] = None):
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        key = hash_token(token.strip())
        await asyncio.to_thread(store.delete_auth_session, key)
        invalidate_token(key)
    return Response(status_code=204)
