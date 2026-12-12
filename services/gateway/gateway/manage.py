"""Operator commands: `python -m gateway.manage create-user --email E [--admin] [--password P] [--reset-password]`.

Accounts for ADMIN_EMAILS are created here, never through the public register route. Applies pending
migrations first. In Docker: `docker compose exec server python -m gateway.manage create-user ...`.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from sherlock_core import config
from sherlock_core.db.migrate import migrate
from sherlock_core.store import get_store

from gateway.passwords import check_password_rules, hash_password
from gateway.routers.auth import valid_email


def _ask_password() -> str | None:
    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != first:
        print("The passwords do not match.", file=sys.stderr)
        return None
    return first


def create_user(args: argparse.Namespace) -> int:
    email = valid_email(args.email)
    if email is None:
        print("Enter a valid email address.", file=sys.stderr)
        return 2
    password = args.password if args.password is not None else _ask_password()
    if password is None:
        return 2
    problem = check_password_rules(password)
    if problem:
        print(problem, file=sys.stderr)
        return 2
    if config.DATABASE_URL:
        migrate(config.DATABASE_URL)
    store = get_store()
    password_hash = hash_password(password)
    existing = store.get_user_by_email(email)
    if existing and not args.reset_password:
        print(f"An account for {email} already exists. Use --reset-password to set a new password.", file=sys.stderr)
        return 1
    if existing:
        store.update_user(str(existing["id"]), {"password_hash": password_hash, "is_anonymous": False})
        print(f"Password reset for {email}.")
    else:
        store.create_user(email=email, anonymous=False, password_hash=password_hash)
        print(f"Created account {email}.")
    if args.admin and email not in config.ADMIN_EMAILS:
        print(f"Note: add {email} to ADMIN_EMAILS in the server's environment (.env) and restart to make it an operator.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gateway.manage")
    sub = parser.add_subparsers(dest="command", required=True)
    cu = sub.add_parser("create-user", help="create an account (or reset its password)")
    cu.add_argument("--email", required=True)
    cu.add_argument("--password", help="omit to be asked (with confirmation)")
    cu.add_argument("--admin", action="store_true", help="remind me to list the email in ADMIN_EMAILS")
    cu.add_argument("--reset-password", action="store_true", help="set a new password on an existing account")
    cu.set_defaults(func=create_user)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
