"""In-process drainers: kick, no double drain, periodic kick, startup drain, graceful shutdown, waker."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from gateway import runner as runner_mod
from gateway import wake
from gateway.main import create_app
from gateway.runner import Drainer, Runner
from sherlock_core import config, jobs, modules
from sherlock_core.modules.base import Module
from sherlock_core.store import MemoryStore, set_store


class Gate(Module):
    """Blocks until the test opens the gate, so 'busy' is observable."""

    name = "gate"
    title = "Gate"
    description = "waits for the test"
    inputs = ("username",)
    queue = "identity"
    release: asyncio.Event
    running = 0
    max_running = 0

    async def run(self, target, ctx):
        cls = type(self)
        cls.running += 1
        cls.max_running = max(cls.max_running, cls.running)
        try:
            await cls.release.wait()
        finally:
            cls.running -= 1
        return [ctx.finding(self, target, platform="example")]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(modules, "_REGISTRY", {"gate": Gate()})
    monkeypatch.setattr(modules, "_loaded", True)
    monkeypatch.setattr(config, "QUEUE_PREFIX", "")
    monkeypatch.setattr(runner_mod, "LINGER_S", 0.0)
    monkeypatch.setattr(jobs, "RETRY_DELAY_S", 0)
    Gate.release = asyncio.Event()
    Gate.running = Gate.max_running = 0
    store = MemoryStore()
    set_store(store)
    yield store
    set_store(None)
    wake.set_runner(None)


def enqueue(store, n=1):
    cid = store.create_case([{"type": "username", "value": "octocat"}], owner_id="u1")["id"]
    for i in range(n):
        store.enqueue_jobs(jobs.plan_scan(cid, "username", f"user{i}"))
    return cid


async def settle(d):
    if d.task:
        await asyncio.wait_for(d.task, timeout=5)


def statuses(store, cid):
    return {j["status"] for j in store.list_jobs(cid)}


async def test_kick_drains_the_queue(env):
    cid = enqueue(env, 2)
    Gate.release.set()
    d = Drainer("identity")
    assert d.kick() is True
    await settle(d)
    assert statuses(env, cid) == {"succeeded"} and not d.busy


async def test_no_double_drain_and_a_small_pool(env):
    cid = enqueue(env, config.WORKER_CONCURRENCY + 2)
    d = Drainer("identity")
    assert d.kick() is True
    await asyncio.sleep(0.05)
    assert d.busy
    task = d.task
    assert d.kick() is False and d.kick() is False
    assert d.task is task
    Gate.release.set()
    await settle(d)
    assert Gate.max_running == config.WORKER_CONCURRENCY      # never more than the pool
    assert statuses(env, cid) == {"succeeded"}


async def test_kick_during_a_drain_triggers_one_more_pass(env):
    enqueue(env, 1)
    d = Drainer("identity")
    d.kick()
    await asyncio.sleep(0.05)
    d.kick()
    assert d._again is True
    Gate.release.set()
    await settle(d)
    assert d._again is False


async def test_runner_kicks_only_known_queues(env):
    cid = enqueue(env, 1)
    Gate.release.set()
    r = Runner(["identity", "infra"])
    assert sorted(r.drainers) == ["identity", "infra"]
    assert r.kick(["media", "nonsense"]) == []
    assert r.kick(["identity"]) == ["identity"]
    assert r.status()["identity"] is True and r.status()["infra"] is False
    await settle(r.drainers["identity"])
    assert statuses(env, cid) == {"succeeded"}
    await r.stop()


async def test_runner_uses_the_queue_prefix(env, monkeypatch):
    monkeypatch.setattr(config, "QUEUE_PREFIX", "local-")
    r = Runner(["identity"])
    assert list(r.drainers) == ["local-identity"] and r.status() == {"identity": False}
    cid = env.create_case([{"type": "username", "value": "x"}], owner_id="u1")["id"]
    env.enqueue_jobs(jobs.plan_scan(cid, "username", "xx"))            # queue "local-identity"
    Gate.release.set()
    assert r.kick(["local-identity"]) == ["local-identity"]
    await settle(r.drainers["local-identity"])
    assert statuses(env, cid) == {"succeeded"}


async def test_start_drains_and_the_periodic_kick_picks_up_late_jobs(env):
    Gate.release.set()
    first = enqueue(env, 1)
    r = Runner(["identity"], periodic_s=0.05)
    r.start()                                       # startup drain
    await settle(r.drainers["identity"])
    assert statuses(env, first) == {"succeeded"}
    late = enqueue(env, 1)                          # nobody kicks: only the timer can find it
    for _ in range(100):
        await asyncio.sleep(0.05)
        if statuses(env, late) == {"succeeded"}:
            break
    assert statuses(env, late) == {"succeeded"}
    await r.stop()
    assert r._ticker is None


async def test_shutdown_stops_claiming_and_hands_back_running_jobs(env, monkeypatch):
    monkeypatch.setattr(runner_mod, "SHUTDOWN_GRACE_S", 0.05)
    monkeypatch.setattr(config, "WORKER_CONCURRENCY", 2)
    cid = enqueue(env, 3)
    r = Runner(["identity"])
    r.start()
    await asyncio.sleep(0.05)                        # two jobs are blocked in the module, one waits for a slot
    d = r.drainers["identity"]
    assert d.busy
    await r.stop()
    assert d.stopping and not d.busy and d.kick() is False
    rows = env.list_jobs(cid)
    assert sorted(j["status"] for j in rows) == ["queued"] * 3
    assert sorted(j["attempts"] for j in rows) == [0, 1, 1]          # both running jobs were handed back


async def test_drain_survives_a_store_outage(monkeypatch):
    def boom():
        raise RuntimeError("DATABASE_URL is not set")

    monkeypatch.setattr(runner_mod, "get_store", boom)
    d = Drainer("identity")
    assert d.kick() is True
    await settle(d)
    assert d.busy is False


async def test_waker_kicks_the_registered_runner_and_never_raises(env):
    await wake.kick_workers(["identity"])                           # no runner registered: a no-op
    cid = enqueue(env, 1)
    Gate.release.set()
    r = Runner(["identity"])
    wake.set_runner(r)
    assert wake.get_waker() is wake.kick_workers
    await wake.kick_workers({"identity", "media"})
    await settle(r.drainers["identity"])
    assert statuses(env, cid) == {"succeeded"}

    def explode(queues=None):
        raise RuntimeError("boom")

    r.kick = explode
    await wake.kick_workers(["identity"])
    await r.stop()


def test_lifespan_starts_and_stops_the_runner_and_health_reports_it(env, monkeypatch):
    monkeypatch.setattr(config, "QUEUES", ["identity", "infra"])
    monkeypatch.setattr(config, "DATABASE_URL", "")
    app = create_app(background=True)
    with TestClient(app) as c:
        assert wake.get_runner() is app.state.runner
        body = c.get("/health").json()
        assert body["ok"] and body["service"] == "sherlock" and body["db"] is True
        assert set(body["queues"]) == {"identity", "infra"}
    assert wake.get_runner() is None
    assert all(d.stopping for d in app.state.runner.drainers.values())


def test_a_case_created_over_http_is_run_in_process(env, monkeypatch):
    from gateway.auth import Principal, get_token_verifier

    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "REQUIRE_SIGN_IN", False)
    monkeypatch.setattr(config, "SEARCHES_PER_SESSION_PER_10M", 0)
    monkeypatch.setattr(config, "SEARCHES_PER_ORIGIN_PER_10M", 0)
    monkeypatch.setattr(config, "SEARCHES_PER_ORIGIN_PER_DAY", 0)
    monkeypatch.setattr(config, "ACTIVE_SEARCHES_PER_SESSION", 0)
    monkeypatch.setattr(config, "QUEUE_BACKLOG_MAX", 0)
    Gate.release.set()
    app = create_app(background=True)

    async def verify(token):
        return Principal("00000000-0000-4000-8000-00000000000a", True)

    app.dependency_overrides[get_token_verifier] = lambda: verify
    with TestClient(app) as c:
        r = c.post("/cases", headers={"Authorization": "Bearer t"},
                   json={"identifiers": [{"type": "username", "value": "octocat"}]})
        assert r.status_code == 201, r.text
        cid = r.json()["case"]["id"]
        for _ in range(100):
            if {j["status"] for j in c.get(f"/cases/{cid}/jobs", headers={"Authorization": "Bearer t"}).json()} == {"succeeded"}:
                break
            import time
            time.sleep(0.05)
        assert {j["status"] for j in env.list_jobs(cid)} == {"succeeded"}
