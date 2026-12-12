"""LISTEN/NOTIFY end to end against a real Postgres: row changes reach broker subscribers."""
import asyncio
import json
import os

import pytest
from gateway import realtime
from gateway.realtime import Listener, make_broker
from sherlock_core.db.migrate import migrate
from sherlock_core.storage_local import LocalObjectStorage
from sherlock_core.store_pg import PostgresStore

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def dsn(tmp_path_factory):
    url = os.getenv("TEST_DATABASE_URL")
    if url:
        yield url
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("no TEST_DATABASE_URL and pgserver is not installed")
    server = pgserver.get_server(tmp_path_factory.mktemp("pgdata-gateway"))
    try:
        yield server.get_uri()
    finally:
        server.cleanup()


@pytest.fixture
def pg(dsn, tmp_path):
    migrate(dsn)
    store = PostgresStore(dsn, storage=LocalObjectStorage(tmp_path, secret="s", base_url="https://api.test"))
    yield store
    store.close()


async def next_event(sub, timeout=5.0, *, table=None, type=None):
    """The next event (skipping others when `table` / `type` are given)."""
    while True:
        e = json.loads(await asyncio.wait_for(sub.queue.get(), timeout))
        if (table is None or e["table"] == table) and (type is None or e["type"] == type):
            return e


async def test_changes_reach_case_and_list_subscribers(pg, dsn):
    owner = pg.create_user()["id"]
    stranger = pg.create_user()["id"]
    broker = make_broker(lambda: pg)
    listener = Listener(dsn, broker)
    list_sub = broker.subscribe(owner, None)
    stranger_sub = broker.subscribe(stranger, None)
    listener.start()
    try:
        await asyncio.sleep(0.5)                                   # let LISTEN take effect
        case = await asyncio.to_thread(pg.create_case, [{"type": "username", "value": "octocat"}], owner_id=owner)
        case_sub = broker.subscribe(owner, case["id"])
        first = await next_event(list_sub)
        assert (first["table"], first["type"], first["id"], first["row"]) == ("cases", "INSERT", case["id"], None)

        await asyncio.to_thread(pg.upsert_entities, case["id"], [{"kind": "email", "value": "a@example.com"}])
        ev = await next_event(case_sub, table="entities")
        assert ev["table"] == "entities" and ev["type"] == "INSERT"
        assert ev["row"]["value"] == "a@example.com" and ev["row"]["case_id"] == case["id"]

        await asyncio.to_thread(pg.update_case, case["id"], {"title": "renamed"})
        ev = await next_event(case_sub, table="cases", type="UPDATE")
        assert ev["row"]["title"] == "renamed"

        await asyncio.to_thread(pg.delete_case, case["id"])
        gone = await next_event(case_sub, table="cases", type="DELETE")
        assert gone["row"] is None and gone["id"] == case["id"]
        assert stranger_sub.queue.empty()                          # never told about someone else's case
    finally:
        await listener.stop()
    assert broker.closed


async def test_listener_reconnects_after_the_connection_is_killed(pg, dsn, monkeypatch):
    monkeypatch.setattr(realtime, "BACKOFF_MIN_S", 0.1)
    import psycopg

    owner = pg.create_user()["id"]
    broker = make_broker(lambda: pg)
    listener = Listener(dsn, broker)
    sub = broker.subscribe(owner, None)
    listener.start()
    try:
        await asyncio.sleep(0.5)
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("select pg_terminate_backend(pid) from pg_stat_activity "
                          "where query like 'LISTEN sherlock_changes%' and pid <> pg_backend_pid()")
        await asyncio.sleep(1.5)                                   # backoff, then LISTEN again
        await asyncio.to_thread(pg.create_case, [{"type": "username", "value": "again"}], owner_id=owner)
        ev = await next_event(sub)
        assert ev["table"] == "cases" and ev["type"] == "INSERT"
    finally:
        await listener.stop()
