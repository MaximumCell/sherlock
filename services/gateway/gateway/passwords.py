"""Password hashing (argon2id via argon2-cffi, library defaults) and the password rules."""
from __future__ import annotations

import contextlib

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

PASSWORD_MIN, PASSWORD_MAX = 8, 128
PASSWORD_RULE = f"Password must be {PASSWORD_MIN} to {PASSWORD_MAX} characters."

_hasher = PasswordHasher()
_dummy: str | None = None


def check_password_rules(password: str) -> str | None:
    """None when the password is acceptable, else the message to show."""
    return None if PASSWORD_MIN <= len(password) <= PASSWORD_MAX else PASSWORD_RULE


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """True when `password` matches `stored_hash`. With no stored hash (unknown email, anonymous or
    legacy account) it still verifies against a dummy hash, so the answer takes about as long."""
    global _dummy
    if not stored_hash:
        if _dummy is None:
            _dummy = _hasher.hash("sherlock-dummy-password")
        with contextlib.suppress(VerificationError):
            _hasher.verify(_dummy, password)
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False
