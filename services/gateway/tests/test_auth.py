"""Our own sign-in: anonymous sessions, email magic links, logout. Real token verifier, MemoryStore."""
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from gateway import auth, mailer
from gateway.auth import Principal, hash_token
from gateway.main import create_app
from gateway.routers import auth as auth_routes
from gateway.routers.cases import get_llm_client
from gateway.visitors import reset_touch_cache
from gateway.wake import get_waker
from sherlock_core import config

FRONT = "https://sherlock.example"


@pytest.fixture
def real(store, llm, monkeypatch):
    """A client that uses the real token verifier (no fake tokens)."""
    monkeypatch.setattr(config, "FRONTEND_ORIGINS", [FRONT])
    monkeypatch.setattr(config, "INTERNAL_SECRET", "test-secret")
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "SMTP_HOST", "")
    monkeypatch.setattr(auth, "_cache", {})
    reset_touch_cache()
    app = create_app()

    async def waker(queues):
        pass

    app.dependency_overrides[get_waker] = lambda: waker
    app.dependency_overrides[get_llm_client] = lambda: llm
    with TestClient(app) as c:
        yield c


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def anon(client):
    r = client.post("/auth/anonymous")
    assert r.status_code == 201, r.text
    return r.json()


def request_link(client, caplog, email="Kit@Example.com", token=None, redirect=FRONT + "/app"):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sherlock.gateway.mailer"):
        r = client.post("/auth/email", json={"email": email, "redirect_to": redirect},
                        headers=bearer(token) if token else {})
    assert r.status_code == 202 and r.json() == {"sent": True}, r.text
    (rec,) = [m for m in caplog.messages if m.startswith("magic link for")]
    return rec


def token_of(log_line):
    return re.search(r"login_token=([\w-]+)", log_line).group(1)


# ----------------------------------------------------------------------------- anonymous
def test_anonymous_session_works_with_me(real):
    body = anon(real)
    assert body["user"]["anonymous"] is True and body["user"]["email"] is None
    me = real.get("/auth/me", headers=bearer(body["token"]))
    assert me.status_code == 200
    assert me.json() == {"id": body["user"]["id"], "anonymous": True, "email": None}


def test_only_the_hash_of_a_token_is_stored(real, store):
    body = anon(real)
    assert hash_token(body["token"]) in store.auth_sessions
    assert body["token"] not in str(store.auth_sessions)


def test_me_needs_a_valid_session(real, store):
    assert real.get("/auth/me").status_code == 401
    assert real.get("/auth/me", headers=bearer("nope")).status_code == 401
    token = anon(real)["token"]
    store.auth_sessions[hash_token(token)]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    auth._cache.clear()
    assert real.get("/auth/me", headers=bearer(token)).status_code == 401


def test_anonymous_sessions_are_rate_limited_per_origin(real):
    codes = [real.post("/auth/anonymous").status_code for _ in range(21)]
    assert codes[:20] == [201] * 20 and codes[20] == 429


# ----------------------------------------------------------------------------- email link
def test_anonymous_user_is_upgraded_in_place(real, caplog, store):
    s = anon(real)
    case = real.post("/cases", headers=bearer(s["token"]),
                     json={"identifiers": [{"type": "username", "value": "octocat"}], "scan": False}).json()["case"]
    line = request_link(real, caplog, token=s["token"])
    assert line.startswith("magic link for kit@example.com: " + FRONT + "/app?login_token=")
    r = real.post("/auth/verify", json={"login_token": token_of(line)})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["user"] == {"id": s["user"]["id"], "anonymous": False, "email": "kit@example.com"}
    me = real.get("/auth/me", headers=bearer(out["token"])).json()
    assert me["id"] == s["user"]["id"] and me["anonymous"] is False
    assert store.get_case(case["id"])["owner_id"] == s["user"]["id"]
    user = store.get_user(s["user"]["id"])
    assert user["email_verified_at"] and user["is_anonymous"] is False


def test_verify_for_an_existing_email_reassigns_cases(real, caplog, store):
    owner = real.post("/auth/anonymous").json()
    existing = store.create_user(email="kit@example.com", anonymous=False)
    guest = anon(real)
    case = real.post("/cases", headers=bearer(guest["token"]),
                     json={"identifiers": [{"type": "username", "value": "octocat"}], "scan": False}).json()["case"]
    line = request_link(real, caplog, token=guest["token"])
    out = real.post("/auth/verify", json={"login_token": token_of(line)}).json()
    assert out["user"]["id"] == existing["id"] != guest["user"]["id"]
    assert store.get_case(case["id"])["owner_id"] == existing["id"]
    assert store.get_user(existing["id"])["email_verified_at"]
    assert owner["user"]["id"] != existing["id"]


def test_verify_without_a_session_creates_a_verified_user(real, caplog, store):
    line = request_link(real, caplog, email="new@example.com")
    out = real.post("/auth/verify", json={"login_token": token_of(line)}).json()
    user = store.get_user(out["user"]["id"])
    assert user["email"] == "new@example.com" and user["is_anonymous"] is False and user["email_verified_at"]
    principal = real.get("/auth/me", headers=bearer(out["token"])).json()
    assert principal["email"] == "new@example.com"


def test_a_login_token_works_once(real, caplog):
    token = token_of(request_link(real, caplog))
    assert real.post("/auth/verify", json={"login_token": token}).status_code == 200
    again = real.post("/auth/verify", json={"login_token": token})
    assert again.status_code == 400
    assert again.json()["detail"] == "This sign-in link has expired or was already used."


def test_expired_and_unknown_login_tokens_are_refused(real, caplog, store):
    token = token_of(request_link(real, caplog))
    store.login_tokens[hash_token(token)]["expires_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    assert real.post("/auth/verify", json={"login_token": token}).status_code == 400
    assert real.post("/auth/verify", json={"login_token": "made-up"}).status_code == 400


def test_session_lifetimes_follow_the_config(real, caplog, store, monkeypatch):
    monkeypatch.setattr(config, "SESSION_DAYS_ANON", 2)
    monkeypatch.setattr(config, "SESSION_DAYS_USER", 5)
    s = anon(real)
    exp = datetime.fromisoformat(store.auth_sessions[hash_token(s["token"])]["expires_at"])
    assert timedelta(days=1, hours=23) < exp - datetime.now(UTC) < timedelta(days=2, minutes=1)
    out = real.post("/auth/verify", json={"login_token": token_of(request_link(real, caplog))}).json()
    exp = datetime.fromisoformat(store.auth_sessions[hash_token(out["token"])]["expires_at"])
    assert timedelta(days=4, hours=23) < exp - datetime.now(UTC) < timedelta(days=5, minutes=1)


# ----------------------------------------------------------------------------- logout
def test_logout_invalidates_the_session_even_when_cached(real):
    token = anon(real)["token"]
    assert real.get("/auth/me", headers=bearer(token)).status_code == 200      # now cached
    assert real.post("/auth/logout", headers=bearer(token)).status_code == 204
    assert real.get("/auth/me", headers=bearer(token)).status_code == 401
    assert real.post("/auth/logout", headers=bearer(token)).status_code == 204   # idempotent
    assert real.post("/auth/logout").status_code == 204


# ----------------------------------------------------------------------------- redirect and limits
@pytest.mark.parametrize("redirect", [
    "https://evil.example/app", "https://sherlock.example.evil.com/", "http://sherlock.example/",
    "javascript:alert(1)", "", "//sherlock.example/app",
])
def test_redirect_to_must_be_an_allowed_origin(real, redirect):
    r = real.post("/auth/email", json={"email": "kit@example.com", "redirect_to": redirect})
    assert r.status_code == 400


@pytest.mark.parametrize("redirect, expected", [
    (FRONT, FRONT + "?login_token="),
    (FRONT + "/", FRONT + "/?login_token="),
    (FRONT + "/in?next=%2Fcases", FRONT + "/in?next=%2Fcases&login_token="),
    ("http://localhost:3000/x", "http://localhost:3000/x?login_token="),
    ("http://127.0.0.1:3000", "http://127.0.0.1:3000?login_token="),
])
def test_allowed_redirects_and_link_shape(real, caplog, redirect, expected):
    line = request_link(real, caplog, redirect=redirect)
    assert expected in line


def test_bad_email_is_rejected(real):
    for email in ("", "nope", "a@b", "two@@example.com"):
        assert real.post("/auth/email", json={"email": email, "redirect_to": FRONT}).status_code == 400


def test_email_requests_are_rate_limited_per_address(real, caplog):
    for _ in range(5):
        request_link(real, caplog)
    r = real.post("/auth/email", json={"email": "kit@example.com", "redirect_to": FRONT})
    assert r.status_code == 429
    assert real.post("/auth/email", json={"email": "other@example.com", "redirect_to": FRONT}).status_code == 202


def test_a_mail_outage_does_not_change_the_answer(real, monkeypatch):
    monkeypatch.setattr(config, "SMTP_HOST", "smtp.invalid")

    def boom(msg):
        raise OSError("down")

    monkeypatch.setattr(mailer, "_send", boom)
    r = real.post("/auth/email", json={"email": "kit@example.com", "redirect_to": FRONT})
    assert r.status_code == 202 and r.json() == {"sent": True}


def test_mailer_sends_through_smtp_with_starttls(monkeypatch):
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            calls.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            calls.append(("starttls",))

        def login(self, user, password):
            calls.append(("login", user, password))

        def send_message(self, msg):
            calls.append(("send", msg["To"], msg["From"], msg.get_content()))

    for key, value in {"SMTP_HOST": "smtp.test", "SMTP_PORT": 2525, "SMTP_USER": "u", "SMTP_PASSWORD": "p",
                       "SMTP_FROM": "Sherlock <no-reply@test>", "SMTP_STARTTLS": True}.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    import asyncio
    assert asyncio.run(mailer.send_magic_link("kit@example.com", "https://x.test/?login_token=abc")) is True
    assert [c[0] for c in calls] == ["connect", "starttls", "login", "send"]
    assert calls[0] == ("connect", "smtp.test", 2525)
    assert "https://x.test/?login_token=abc" in calls[3][3] and calls[3][2] == "Sherlock <no-reply@test>"


# ----------------------------------------------------------------------------- verifier
async def test_verifier_resolves_and_caches(store, monkeypatch):
    monkeypatch.setattr(auth, "_cache", {})
    user = store.create_user(email="kit@example.com", anonymous=False)
    store.update_user(user["id"], {"email_verified_at": datetime.now(UTC).isoformat()})
    store.create_auth_session(user["id"], hash_token("tok"), datetime.now(UTC) + timedelta(days=1))
    calls = []
    real_get = store.get_auth_session
    store.get_auth_session = lambda h: calls.append(h) or real_get(h)

    expected = Principal(user["id"], False, "kit@example.com", True)
    assert await auth.verify_session_token("tok") == expected
    assert await auth.verify_session_token("tok") == expected
    assert len(calls) == 1                                           # the second answer came from the cache
    assert await auth.verify_session_token("bad") is None
    assert await auth.verify_session_token("bad") is None
    assert len(calls) == 3                                           # failures are not cached

    auth.invalidate_token(hash_token("tok"))
    await auth.verify_session_token("tok")
    assert len(calls) == 4                                           # invalidation forces a lookup

    monkeypatch.setattr(auth, "CACHE_TTL_S", -1.0)
    auth._cache.clear()
    await auth.verify_session_token("tok")
    await auth.verify_session_token("tok")
    assert len(calls) == 6                                           # expired entries are re-verified


async def test_unverified_email_is_not_a_verified_principal(store, monkeypatch):
    monkeypatch.setattr(auth, "_cache", {})
    user = store.create_user(email="kit@example.com", anonymous=False)
    store.create_auth_session(user["id"], hash_token("t"), datetime.now(UTC) + timedelta(days=1))
    p = await auth.verify_session_token("t")
    assert p.email == "kit@example.com" and p.email_verified is False


def test_redirect_helper_boundaries(monkeypatch):
    monkeypatch.setattr(config, "FRONTEND_ORIGINS", [FRONT + "/"])
    assert auth_routes.redirect_allowed(FRONT + "/x") and not auth_routes.redirect_allowed(FRONT + "x.evil.com")
