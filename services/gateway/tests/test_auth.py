"""Our own sign-in: anonymous sessions, email + password accounts, JWT tokens. Real verifier, MemoryStore."""
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from gateway import auth, manage
from gateway.auth import Principal
from gateway.main import create_app
from gateway.passwords import hash_password
from gateway.routers.cases import get_llm_client
from gateway.service import is_operator
from gateway.visitors import reset_touch_cache
from gateway.wake import get_waker
from sherlock_core import config

SECRET = "test-jwt-secret-with-enough-length-0123456789"
PASSWORD = "correct horse battery"


@pytest.fixture
def real(store, llm, monkeypatch):
    """A client that uses the real token verifier (no fake tokens)."""
    monkeypatch.setattr(config, "FRONTEND_ORIGINS", ["https://sherlock.example"])
    monkeypatch.setattr(config, "INTERNAL_SECRET", "test-secret")
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "JWT_SECRET", SECRET)
    monkeypatch.setattr(config, "ADMIN_EMAILS", frozenset({"operator@example.com"}))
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


def register(client, email="Kit@Example.com", password=PASSWORD, token=None):
    return client.post("/auth/register", json={"email": email, "password": password},
                       headers=bearer(token) if token else {})


def login(client, email="kit@example.com", password=PASSWORD, token=None):
    return client.post("/auth/login", json={"email": email, "password": password},
                       headers=bearer(token) if token else {})


def make_case(client, token):
    r = client.post("/cases", headers=bearer(token),
                    json={"identifiers": [{"type": "username", "value": "octocat"}], "scan": False})
    assert r.status_code == 201, r.text
    return r.json()["case"]


# ----------------------------------------------------------------------------- anonymous
def test_anonymous_session_works_with_me(real):
    body = anon(real)
    assert body["user"]["anonymous"] is True and body["user"]["email"] is None
    me = real.get("/auth/me", headers=bearer(body["token"]))
    assert me.status_code == 200
    assert me.json() == {"id": body["user"]["id"], "anonymous": True, "email": None}


def test_tokens_are_jwts_with_the_documented_claims(real, monkeypatch):
    monkeypatch.setattr(config, "SESSION_DAYS_USER", 5)
    a = anon(real)
    claims = jwt.decode(a["token"], SECRET, algorithms=["HS256"])
    assert claims["sub"] == a["user"]["id"] and claims["anon"] is True and claims["email"] is None
    assert timedelta(days=364) < datetime.fromtimestamp(claims["exp"], UTC) - datetime.now(UTC) <= timedelta(days=365, minutes=1)
    out = register(real).json()
    claims = jwt.decode(out["token"], SECRET, algorithms=["HS256"])
    assert claims["anon"] is False and claims["email"] == "kit@example.com" and claims["iat"]
    assert timedelta(days=4, hours=23) < datetime.fromtimestamp(claims["exp"], UTC) - datetime.now(UTC) <= timedelta(days=5, minutes=1)


def test_me_needs_a_valid_token(real):
    assert real.get("/auth/me").status_code == 401
    assert real.get("/auth/me", headers=bearer("nope")).status_code == 401


def test_anonymous_sessions_are_rate_limited_per_origin(real):
    codes = [real.post("/auth/anonymous").status_code for _ in range(21)]
    assert codes[:20] == [201] * 20 and codes[20] == 429


# ----------------------------------------------------------------------------- register
def test_register_upgrades_the_anonymous_user_in_place(real, store):
    s = anon(real)
    case = make_case(real, s["token"])
    r = register(real, token=s["token"])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["user"] == {"id": s["user"]["id"], "anonymous": False, "email": "kit@example.com"}
    assert real.get("/auth/me", headers=bearer(out["token"])).json() == {
        "id": s["user"]["id"], "anonymous": False, "email": "kit@example.com"}
    assert store.get_case(case["id"])["owner_id"] == s["user"]["id"]
    user = store.get_user(s["user"]["id"])
    assert user["is_anonymous"] is False and user["password_hash"].startswith("$argon2id$")
    assert PASSWORD not in str(user)
    # the old anonymous token now resolves to the account
    assert real.get("/auth/me", headers=bearer(s["token"])).json()["anonymous"] is False


def test_register_without_a_session_creates_an_account(real, store):
    out = register(real).json()
    user = store.get_user(out["user"]["id"])
    assert user["email"] == "kit@example.com" and user["is_anonymous"] is False


def test_register_twice_is_a_409(real):
    assert register(real).status_code == 201
    r = register(real, email="KIT@example.com")
    assert r.status_code == 409 and r.json()["detail"] == "An account with this email already exists."


@pytest.mark.parametrize("email, password, message", [
    ("", PASSWORD, "Enter a valid email address."),
    ("nope", PASSWORD, "Enter a valid email address."),
    ("a@b", PASSWORD, "Enter a valid email address."),
    ("kit@example.com", "short", "Password must be 8 to 128 characters."),
    ("kit@example.com", "x" * 129, "Password must be 8 to 128 characters."),
    ("kit@example.com", "", "Password must be 8 to 128 characters."),
])
def test_register_validates_input(real, email, password, message):
    r = register(real, email=email, password=password)
    assert r.status_code == 400 and r.json()["detail"] == message


def test_password_length_limits_are_inclusive(real):
    assert register(real, email="a@example.com", password="x" * 8).status_code == 201
    assert register(real, email="b@example.com", password="x" * 128).status_code == 201


def test_admin_emails_cannot_register(real, store):
    r = register(real, email="Operator@Example.com")
    assert r.status_code == 403 and r.json()["detail"] == "This account is created on the server."
    assert store.get_user_by_email("operator@example.com") is None


def test_registrations_are_rate_limited_per_origin(real):
    codes = [register(real, email=f"u{i}@example.com").status_code for i in range(11)]
    assert codes[:10] == [201] * 10 and codes[10] == 429


# ----------------------------------------------------------------------------- login
def test_login_returns_a_token_for_the_account(real):
    uid = register(real).json()["user"]["id"]
    r = login(real, email="KIT@example.com")
    assert r.status_code == 200
    assert r.json()["user"] == {"id": uid, "anonymous": False, "email": "kit@example.com"}
    assert real.get("/auth/me", headers=bearer(r.json()["token"])).json()["email"] == "kit@example.com"


def test_wrong_password_and_unknown_email_look_the_same(real):
    register(real)
    wrong = login(real, password="not the password")
    unknown = login(real, email="nobody@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Wrong email or password."}


def test_login_for_an_unknown_email_still_verifies_a_hash(real, monkeypatch):
    from gateway import passwords
    calls = []

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def verify(self, h, p):
            calls.append(h)
            return self.inner.verify(h, p)

        def hash(self, p):
            return self.inner.hash(p)

    monkeypatch.setattr(passwords, "_hasher", Spy(passwords._hasher))
    login(real, email="nobody@example.com")
    assert len(calls) == 1


def test_anonymous_accounts_and_passwordless_users_cannot_log_in(real, store):
    store.create_user(email="old@example.com", anonymous=False)          # legacy magic-link account
    assert login(real, email="old@example.com", password=PASSWORD).status_code == 401


def test_login_moves_the_anonymous_callers_cases_to_the_account(real, store):
    uid = register(real).json()["user"]["id"]
    guest = anon(real)
    case = make_case(real, guest["token"])
    r = login(real, token=guest["token"])
    assert r.status_code == 200 and r.json()["user"]["id"] == uid != guest["user"]["id"]
    assert store.get_case(case["id"])["owner_id"] == uid


def test_a_failed_login_moves_nothing(real, store):
    register(real)
    guest = anon(real)
    case = make_case(real, guest["token"])
    assert login(real, password="wrong password", token=guest["token"]).status_code == 401
    assert store.get_case(case["id"])["owner_id"] == guest["user"]["id"]


def test_login_is_rate_limited_per_email_and_per_origin(real):
    register(real)
    codes = [login(real, password="bad password!").status_code for _ in range(11)]
    assert codes[:10] == [401] * 10 and codes[10] == 429
    assert login(real, email="someone-else@example.com").status_code == 401      # another address is unaffected
    codes = [login(real, email=f"n{i}@example.com").status_code for i in range(25)]
    assert codes.count(401) == 19 and codes[-1] == 429                              # 30 per origin, 11 used


# ----------------------------------------------------------------------------- tokens
def test_expired_token_is_401(real, store):
    user = store.create_user(email="kit@example.com", anonymous=False)
    now = datetime.now(UTC)
    token = jwt.encode({"sub": user["id"], "anon": False, "email": "kit@example.com",
                        "iat": now - timedelta(days=2), "exp": now - timedelta(seconds=1)}, SECRET, algorithm="HS256")
    assert real.get("/auth/me", headers=bearer(token)).status_code == 401


def test_bad_signature_and_wrong_algorithm_are_401(real, store):
    user = store.create_user(email="kit@example.com", anonymous=False)
    claims = {"sub": user["id"], "exp": datetime.now(UTC) + timedelta(days=1)}
    forged = jwt.encode(claims, "another-secret-that-is-long-enough-123456", algorithm="HS256")
    assert real.get("/auth/me", headers=bearer(forged)).status_code == 401
    unsigned = jwt.encode(claims, key=None, algorithm="none")
    assert real.get("/auth/me", headers=bearer(unsigned)).status_code == 401
    no_exp = jwt.encode({"sub": user["id"]}, SECRET, algorithm="HS256")
    assert real.get("/auth/me", headers=bearer(no_exp)).status_code == 401
    good = jwt.encode(claims, SECRET, algorithm="HS256")
    assert real.get("/auth/me", headers=bearer(good)).status_code == 200


def test_deleted_user_is_401_once_the_cache_expires(real, store):
    token = anon(real)["token"]
    assert real.get("/auth/me", headers=bearer(token)).status_code == 200
    del store.users[jwt.decode(token, SECRET, algorithms=["HS256"])["sub"]]
    auth._cache.clear()
    assert real.get("/auth/me", headers=bearer(token)).status_code == 401


def test_missing_jwt_secret_fails_cleanly(real, monkeypatch, store):
    good_token = anon(real)["token"]
    monkeypatch.setattr(config, "JWT_SECRET", "")
    auth._cache.clear()
    for r in (real.post("/auth/anonymous"), register(real), login(real)):
        assert r.status_code == 503 and "JWT_SECRET" in r.json()["detail"]
    assert len(store.users) == 1                                   # only the guest from before; nothing new
    assert real.get("/auth/me", headers=bearer(good_token)).status_code == 401      # nothing verifies without a secret


async def test_verifier_resolves_and_caches(store, monkeypatch):
    monkeypatch.setattr(config, "JWT_SECRET", SECRET)
    monkeypatch.setattr(auth, "_cache", {})
    user = store.create_user(email="kit@example.com", anonymous=False)
    token = auth.issue_token(user)
    calls = []
    real_get = store.get_user
    store.get_user = lambda uid: calls.append(uid) or real_get(uid)

    expected = Principal(user["id"], False, "kit@example.com")
    assert await auth.verify_session_token(token) == expected
    assert await auth.verify_session_token(token) == expected
    assert len(calls) == 1                                           # the second answer came from the cache
    assert await auth.verify_session_token("bad") is None
    assert len(calls) == 1                                           # bad signatures never reach the store

    auth.invalidate_user(user["id"])
    await auth.verify_session_token(token)
    assert len(calls) == 2                                           # invalidation forces a lookup

    monkeypatch.setattr(auth, "CACHE_TTL_S", -1.0)
    auth._cache.clear()
    await auth.verify_session_token(token)
    await auth.verify_session_token(token)
    assert len(calls) == 4                                           # expired entries are re-verified


def test_logout_answers_204_without_or_with_a_token(real):
    token = anon(real)["token"]
    assert real.post("/auth/logout", headers=bearer(token)).status_code == 204
    assert real.post("/auth/logout").status_code == 204


# ----------------------------------------------------------------------------- operator
def test_operator_check_with_a_password_account(store, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_EMAILS", frozenset({"operator@example.com"}))
    assert is_operator(Principal("u", False, "Operator@Example.com"))
    assert not is_operator(Principal("u", False, "kit@example.com"))
    assert not is_operator(Principal("u", True, "operator@example.com"))
    assert not is_operator(Principal("u", False, None))


def test_a_cli_created_operator_can_sign_in_and_use_the_panel(real, store):
    assert manage.main(["create-user", "--email", "Operator@Example.com", "--password", PASSWORD, "--admin"]) == 0
    token = login(real, email="operator@example.com").json()["token"]
    assert real.get("/admin/overview", headers=bearer(token)).status_code == 200
    plain = register(real).json()["token"]
    assert real.get("/admin/overview", headers=bearer(plain)).status_code == 404       # hidden from non-operators


# ----------------------------------------------------------------------------- CLI
def test_cli_creates_a_user_who_can_log_in(real, store, capsys):
    assert manage.main(["create-user", "--email", "New@Example.com", "--password", "a long password"]) == 0
    user = store.get_user_by_email("new@example.com")
    assert user["is_anonymous"] is False and user["password_hash"].startswith("$argon2id$")
    assert "Created" in capsys.readouterr().out
    assert login(real, email="new@example.com", password="a long password").status_code == 200


def test_cli_refuses_to_overwrite_and_resets_on_request(real, store, capsys):
    store.create_user(email="kit@example.com", anonymous=False, password_hash=hash_password("old password"))
    assert manage.main(["create-user", "--email", "kit@example.com", "--password", "new password"]) == 1
    assert "--reset-password" in capsys.readouterr().err
    assert login(real, password="old password").status_code == 200
    assert manage.main(["create-user", "--email", "kit@example.com", "--password", "new password",
                        "--reset-password"]) == 0
    assert login(real, password="old password").status_code == 401
    assert login(real, password="new password").status_code == 200


def test_cli_prompts_with_confirmation(store, monkeypatch, capsys):
    answers = iter(["prompted password", "prompted password"])
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt="": next(answers))
    assert manage.main(["create-user", "--email", "p@example.com"]) == 0
    assert store.get_user_by_email("p@example.com")["password_hash"]
    answers = iter(["one password", "another password"])
    assert manage.main(["create-user", "--email", "q@example.com"]) == 2
    assert "do not match" in capsys.readouterr().err
    assert store.get_user_by_email("q@example.com") is None


def test_cli_validates_and_reminds_about_admin_emails(store, monkeypatch, capsys):
    monkeypatch.setattr(config, "ADMIN_EMAILS", frozenset())
    assert manage.main(["create-user", "--email", "bad", "--password", PASSWORD]) == 2
    assert manage.main(["create-user", "--email", "ok@example.com", "--password", "short"]) == 2
    capsys.readouterr()
    assert manage.main(["create-user", "--email", "ok@example.com", "--password", PASSWORD, "--admin"]) == 0
    assert "ADMIN_EMAILS" in capsys.readouterr().out
    monkeypatch.setattr(config, "ADMIN_EMAILS", frozenset({"op@example.com"}))
    assert manage.main(["create-user", "--email", "op@example.com", "--password", PASSWORD, "--admin"]) == 0
    assert "ADMIN_EMAILS" not in capsys.readouterr().out


