"""Shared fixtures: a real Postgres for the PostgresStore tests.

Uses TEST_DATABASE_URL when set, else an embedded server from `pgserver`, else the tests skip.
"""
from __future__ import annotations

import os

import psycopg
import pytest

_TABLES = ("cases, users, rate_limits, visitor_sessions, search_log, audit_log, login_tokens")


@pytest.fixture(scope="session")
def pg_dsn(tmp_path_factory):
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        yield url
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("no TEST_DATABASE_URL and pgserver is not installed")
    server = pgserver.get_server(tmp_path_factory.mktemp("pgdata"))
    try:
        yield server.get_uri()
    finally:
        server.cleanup()


@pytest.fixture(scope="session")
def _pg_store(pg_dsn, tmp_path_factory):
    from sherlock_core.db.migrate import migrate
    from sherlock_core.storage_local import LocalObjectStorage
    from sherlock_core.store_pg import PostgresStore

    migrate(pg_dsn)
    store = PostgresStore(pg_dsn, storage=LocalObjectStorage(tmp_path_factory.mktemp("media"),
                                                             secret="test-secret", base_url="https://api.test"))
    yield store
    store.close()


@pytest.fixture
def pg_store(_pg_store, pg_dsn):
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(f"truncate {_TABLES} restart identity cascade")
        conn.execute("delete from app_settings where key <> 'scans_paused'")
        conn.execute("update app_settings set value = 'false'::jsonb where key = 'scans_paused'")
    return _pg_store
