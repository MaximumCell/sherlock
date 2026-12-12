"""PostgresStore against a real Postgres (see conftest.py), the migration runner and LocalObjectStorage."""
from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from sherlock_core.db.migrate import migrate, migration_files
from sherlock_core.models import make_finding
from sherlock_core.storage_local import LocalObjectStorage, content_type_for, sign, verify_signed
from sherlock_core.store import MemoryStore, Store

U1 = "00000000-0000-4000-8000-000000000001"
U2 = "00000000-0000-4000-8000-000000000002"


def _case(s, owner=U1, **kw):
    return s.create_case([{"type": "username", "value": "kit"}], owner_id=owner, **kw)["id"]


def _job(case_id, module="m", queue="identity", batch=None, **kw):
    return {"case_id": case_id, "queue": queue, "module": module, "batch_id": batch,
            "target_type": "username", "target_value": "kit", **kw}


def _finding(cid, value="kit", platform="github", status="found", **kw):
    return make_finding(case_id=cid, identifier_type="username", identifier_value=value, source_tool="t",
                        platform=platform, status=status, **kw)


def _past(s, job_id, **cols):
    sets = ", ".join(f"{c} = now() - make_interval(secs => %s)" for c in cols)
    with s.pool.connection() as conn:
        conn.execute(f"update jobs set {sets} where id = %s", [*cols.values(), job_id])


# ----------------------------------------------------------------------------- every Store method is implemented
def test_postgres_store_implements_every_store_method():
    from sherlock_core.store_pg import PostgresStore
    for name, fn in vars(Store).items():
        if callable(fn) and not name.startswith("_") and "raise NotImplementedError" in _src(fn):
            assert name in vars(PostgresStore), name
            assert name in vars(MemoryStore) or name == "search_stats", name


def _src(fn) -> str:
    import inspect
    return inspect.getsource(fn)


# ----------------------------------------------------------------------------- migrations
def test_migration_runner_is_idempotent_and_ordered(pg_dsn):
    name = f"sherlock_mig_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(f'create database "{name}"')
    base = psycopg.conninfo.conninfo_to_dict(pg_dsn)
    dsn = psycopg.conninfo.make_conninfo(**{**base, "dbname": name})
    try:
        assert migrate(dsn) == [p.stem for p in migration_files()]
        assert migrate(dsn) == []
        with psycopg.connect(dsn) as conn:
            versions = [r[0] for r in conn.execute("select version from schema_migrations order by version")]
            assert versions == [p.stem for p in migration_files()]
            assert conn.execute("select to_regclass('public.login_tokens')").fetchone()[0] is not None
    finally:
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(f'drop database "{name}" with (force)')


def test_migration_runner_applies_new_files_and_rolls_back_failures(pg_dsn, tmp_path):
    name = f"sherlock_mig_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(f'create database "{name}"')
    dsn = psycopg.conninfo.make_conninfo(**{**psycopg.conninfo.conninfo_to_dict(pg_dsn), "dbname": name})
    try:
        (tmp_path / "0001_a.sql").write_text("create table a (id int);")
        assert migrate(dsn, tmp_path) == ["0001_a"]
        (tmp_path / "0002_bad.sql").write_text("create table b (id int); select nope();")
        with pytest.raises(psycopg.Error):
            migrate(dsn, tmp_path)
        (tmp_path / "0002_bad.sql").write_text("create table b (id int);")
        assert migrate(dsn, tmp_path) == ["0002_bad"]   # the failed attempt left nothing behind
    finally:
        with psycopg.connect(pg_dsn, autocommit=True) as conn:
            conn.execute(f'drop database "{name}" with (force)')


def test_notify_trigger_fires_with_a_tiny_payload(pg_store, pg_dsn):
    import json
    with psycopg.connect(pg_dsn, autocommit=True) as listener:
        listener.execute("listen sherlock_changes")
        cid = _case(pg_store)
        pg_store.enqueue_jobs([_job(cid)])
        pg_store.delete_case(cid)
        got = [json.loads(n.payload) for n in listener.notifies(timeout=3, stop_after=5)]
    assert {"table": "cases", "type": "INSERT", "id": cid, "case_id": cid} in got
    job_events = [g for g in got if g["table"] == "jobs"]
    assert job_events and all(g["case_id"] == cid and set(g) == {"table", "type", "id", "case_id"} for g in job_events)
    assert any(g["table"] == "cases" and g["type"] == "DELETE" for g in got)


# ----------------------------------------------------------------------------- cases
def test_case_roundtrip_shapes(pg_store):
    s = pg_store
    c = s.create_case([{"type": "email", "value": "a@b.c"}], owner_id=U1, title="T", tags=["x", "y"])
    assert isinstance(c["id"], str) and isinstance(c["created_at"], str) and c["created_at"].endswith("+00:00")
    assert c["identifiers"] == [{"type": "email", "value": "a@b.c"}] and c["tags"] == ["x", "y"]
    assert c["notes"] == "" and c["status"] == "new" and c["is_demo"] is False and c["archived_at"] is None
    assert s.get_case(c["id"])["title"] == "T" and s.get_case("not-a-uuid") is None
    assert s.get_case(str(uuid.uuid4())) is None
    upd = s.update_case(c["id"], {"title": "New", "identifiers": [{"type": "username", "value": "z"}], "notes": "n"})
    assert upd["title"] == "New" and upd["identifiers"][0]["value"] == "z" and upd["updated_at"] >= c["updated_at"]
    assert s.update_case(str(uuid.uuid4()), {"title": "x"}) is None
    s.create_case([], owner_id=None)
    assert [x["id"] for x in s.list_cases(U1)] == [c["id"]] and len(s.list_cases(None)) == 1
    assert s.list_cases(U2) == []


def test_delete_case_cascades_and_keeps_search_log(pg_store):
    s = pg_store
    cid = _case(s)
    s.upsert_findings([_finding(cid)], cid)
    s.enqueue_jobs([_job(cid)])
    s.log(cid, "report", "agent", {"k": 1})
    s.log_search({"user_id": U1, "case_id": cid, "target_type": "username", "target_value": "kit", "outcome": "accepted"})
    s.delete_case(cid)
    assert s.get_case(cid) is None and s.list_findings(cid) == [] and s.list_jobs(cid) == []
    [row] = s.list_searches()
    assert row["case_id"] is None
    assert s.list_audit(cid) == [] and s.list_audit()[0]["case_id"] is None


# ----------------------------------------------------------------------------- findings
def test_upsert_findings_is_idempotent_by_finding_key_and_keeps_curated(pg_store):
    s = pg_store
    cid = _case(s)
    f = _finding(cid, meta={"a": 1})
    [first] = s.upsert_findings([f, f], cid)               # duplicates inside one batch collapse
    assert first["extra_metadata"]["a"] == 1 and first["module"] == "t" and first["curated"] is False
    s.set_curated(first["id"], True)
    [again] = s.upsert_findings([_finding(cid, meta={"a": 2}, status="not_found")], cid)
    assert again["id"] == first["id"] and again["extra_metadata"]["a"] == 2 and again["status"] == "not_found"
    assert again["curated"] is True                         # a rescan never touches curated
    assert len(s.list_findings(cid)) == 1
    assert s.upsert_findings([], cid) == []


def test_breach_rows_for_one_identifier_stay_separate_and_filters_work(pg_store):
    s = pg_store
    cid = _case(s)
    rows = [make_finding(case_id=cid, identifier_type="email", identifier_value="a@b.c", source_tool="xposedornot",
                         platform="breach", meta={"breach_name": n}, discriminator=n) for n in ("Adobe", "LinkedIn")]
    s.upsert_findings(rows + [_finding(cid, status="not_found")], cid, job_id=None)
    assert len(s.list_findings(cid)) == 3
    assert len(s.list_findings(cid, status="found")) == 2
    first = s.list_findings(cid)[0]
    s.set_curated(first["id"], True)
    assert [f["id"] for f in s.list_findings(cid, curated=True)] == [first["id"]]
    assert s.get_finding(first["id"])["curated"] is True
    assert s.get_finding("nope") is None and s.set_curated(str(uuid.uuid4()), True) is None


def test_findings_keep_the_job_id(pg_store):
    s = pg_store
    cid = _case(s)
    [job] = s.enqueue_jobs([_job(cid)])
    [f] = s.upsert_findings([_finding(cid)], cid, job_id=job["id"])
    assert f["job_id"] == job["id"]


# ----------------------------------------------------------------------------- correlations
def _corr(key, **kw):
    return {"type": "shared_email", "corr_key": key, "matched_value": "a@b.c", "entities_involved": ["f1", "f2"],
            "confidence": 0.9, "evidence": ["e"], "priority": 1.0, **kw}


def test_sync_correlations_keeps_review_decisions_and_prunes(pg_store):
    s = pg_store
    cid = _case(s)
    rows = {r["corr_key"]: r for r in s.sync_correlations(cid, [_corr("a"), _corr("b", priority=5.0), _corr("c")])}
    assert set(rows) == {"a", "b", "c"} and all(r["status"] == "pending" for r in rows.values())
    assert [r["corr_key"] for r in s.list_correlations(cid)][0] == "b"           # priority desc
    s.set_correlation_status(rows["a"]["id"], "approved", note="yes")
    s.set_correlation_status(rows["b"]["id"], "rejected")
    manual = s.insert_correlation({**_corr("manual:1"), "status": "approved"}, cid)
    out = {r["corr_key"]: r for r in s.sync_correlations(
        cid, [_corr("a", entities_involved=["f1", "f2", "f3"], confidence=0.5), _corr("b")])}
    assert out["a"]["status"] == "approved" and out["a"]["review_note"] == "yes" and out["a"]["reviewed"] is True
    assert out["a"]["entities_involved"] == ["f1", "f2", "f3"] and out["a"]["confidence"] == 0.5
    assert out["a"]["reviewed_at"]
    assert out["b"]["status"] == "rejected"
    assert "c" not in out                                      # pending and no longer produced: deleted
    assert manual["id"] == out["manual:1"]["id"]               # manual links are never touched
    assert len(s.list_correlations(cid, status="approved")) == 2
    assert s.get_correlation(out["a"]["id"])["corr_key"] == "a" and s.get_correlation("x") is None
    back = s.set_correlation_status(out["a"]["id"], "pending")
    assert back["status"] == "pending" and back["reviewed_at"] is None and back["reviewed"] is False


def test_sync_correlations_same_account_status(pg_store):
    s = pg_store
    cid = _case(s)
    merge = _corr("m", type="same_account", status="approved", matched_value="github:kit")
    link = _corr("l")
    rows = {r["corr_key"]: r for r in s.sync_correlations(cid, [merge, link])}
    assert rows["m"]["status"] == "approved" and rows["m"]["reviewed_at"]
    assert rows["l"]["status"] == "pending" and rows["l"]["reviewed_at"] is None
    s.set_correlation_status(rows["m"]["id"], "rejected")       # the user splits the account
    rows = {r["corr_key"]: r for r in s.sync_correlations(cid, [merge, link])}
    assert rows["m"]["status"] == "rejected"
    rows = {r["corr_key"]: r for r in s.sync_correlations(cid, [{**merge, "corr_key": "m2"}])}
    assert set(rows) == {"m", "m2"}                              # the split is kept
    rows = {r["corr_key"]: r for r in s.sync_correlations(cid, [])}
    assert set(rows) == {"m"}                                    # the automatic merge no longer applies


# ----------------------------------------------------------------------------- entities
def test_entities(pg_store):
    s = pg_store
    cid = _case(s)
    s.upsert_entities(cid, [{"kind": "username", "value": "kit", "is_seed": True}, {"kind": "email", "value": "a@b.c"}])
    s.upsert_entities(cid, [{"kind": "username", "value": "kit", "is_seed": False}])   # existing rows are left alone
    s.upsert_entities(cid, [])
    ents = s.list_entities(cid)
    assert len(ents) == 2 and [e for e in ents if e["kind"] == "username"][0]["is_seed"] is True
    s.mark_entity_scanned(cid, "username", "kit")
    assert {e["kind"]: e["scanned"] for e in s.list_entities(cid)} == {"username": True, "email": False}


# ----------------------------------------------------------------------------- jobs
def test_claim_job_basics_and_exclusions(pg_store):
    s = pg_store
    cid = _case(s)
    assert s.claim_job("identity", "w1") is None
    s.enqueue_jobs([_job(cid, module="whatsmyname"), _job(cid, module="github"), _job(cid, queue="infra")])
    job = s.claim_job("identity", "w1", ["whatsmyname"])
    assert job["module"] == "github" and job["status"] == "running" and job["locked_by"] == "w1"
    assert job["attempts"] == 1 and job["started_at"] and job["heartbeat_at"] and isinstance(job["id"], str)
    assert s.claim_job("identity", "w2", ["whatsmyname"]) is None         # only the excluded module is left
    assert s.claim_job("identity", "w2")["module"] == "whatsmyname"
    assert s.claim_job("infra", "w3")["queue"] == "infra"


def test_claim_job_respects_run_after(pg_store):
    s = pg_store
    cid = _case(s)
    s.enqueue_jobs([_job(cid, run_after=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())])
    assert s.claim_job("identity", "w") is None
    assert s.count_queued("identity") == 1


def test_claim_job_is_round_robin_between_cases(pg_store):
    s = pg_store
    a, b = _case(s), _case(s)
    s.enqueue_jobs([_job(a, module=f"a{i}") for i in range(3)])
    time.sleep(0.01)
    s.enqueue_jobs([_job(b, module="b0")])
    first = s.claim_job("identity", "w")
    assert first["case_id"] == a                              # oldest overall
    second = s.claim_job("identity", "w")
    assert second["case_id"] == b                             # case a already has a running job
    assert s.claim_job("identity", "w")["case_id"] == a


def test_claim_job_requeues_or_fails_stale_jobs(pg_store):
    s = pg_store
    cid = _case(s)
    s.enqueue_jobs([_job(cid, module="x"), _job(cid, module="y", max_attempts=1)])
    x = s.claim_job("identity", "w1")
    y = s.claim_job("identity", "w1")
    _past(s, x["id"], heartbeat_at=1000)
    _past(s, y["id"], heartbeat_at=1000)
    again = s.claim_job("identity", "w2")                     # stale x goes back to queued and is claimed again
    assert again["id"] == x["id"] and again["attempts"] == 2 and again["locked_by"] == "w2"
    dead = s.get_job(y["id"])
    assert dead["status"] == "failed" and dead["error"] == "worker lost: no heartbeat" and dead["finished_at"]


def test_job_lifecycle_heartbeat_complete_cancel(pg_store):
    s = pg_store
    cid = _case(s)
    batch = str(uuid.uuid4())
    j1, j2, j3 = s.enqueue_jobs([_job(cid, batch=batch), _job(cid, batch=batch), _job(cid, batch=None)])
    assert j1["status"] == "queued" and j1["params"] == {} and j1["max_attempts"] == 3 and j1["progress"] == 0
    s.heartbeat(j1["id"], 50, "half")                          # not running yet: ignored
    assert s.get_job(j1["id"])["progress"] == 0
    claimed = s.claim_job("identity", "w")
    s.heartbeat(claimed["id"], 150, "half")
    got = s.get_job(claimed["id"])
    assert got["progress"] == 100 and got["progress_note"] == "half"
    s.complete_job(claimed["id"], {"found": 2})
    done = s.get_job(claimed["id"])
    assert done["status"] == "succeeded" and done["result"] == {"found": 2} and done["locked_by"] is None
    assert s.cancel_job(claimed["id"])["status"] == "succeeded"           # finished jobs are left alone
    assert s.cancel_job(j3["id"])["status"] == "cancelled"
    cancelled = s.cancel_batch(cid, batch)
    assert {r["id"] for r in cancelled} <= {j1["id"], j2["id"]} and all(r["status"] == "cancelled" for r in cancelled)
    assert s.list_jobs(cid, active_only=True) == []
    assert len(s.list_jobs(cid)) == 3 and s.cancel_job("x") is None


def test_fail_job_retries_then_fails(pg_store):
    s = pg_store
    cid = _case(s)
    s.enqueue_jobs([_job(cid, max_attempts=2)])
    job = s.claim_job("identity", "w")
    r = s.fail_job(job["id"], "boom", retry=True, delay_s=30)
    assert r["status"] == "queued" and r["error"] == "boom" and r["locked_by"] is None
    assert datetime.fromisoformat(r["run_after"]) > datetime.now(UTC) + timedelta(seconds=20)
    assert s.claim_job("identity", "w") is None                # waiting for the retry delay
    _past(s, job["id"], run_after=1)
    job = s.claim_job("identity", "w")
    assert job["attempts"] == 2
    r = s.fail_job(job["id"], "boom2")
    assert r["status"] == "failed" and r["finished_at"]
    s.enqueue_jobs([_job(cid)])
    j = s.claim_job("identity", "w")
    assert s.fail_job(j["id"], "x", retry=False)["status"] == "failed"
    assert s.fail_job(str(uuid.uuid4()), "x") is None


def test_queue_summaries(pg_store):
    s = pg_store
    a, b = _case(s, U1), _case(s, U2)
    ba, bb = str(uuid.uuid4()), str(uuid.uuid4())
    s.enqueue_jobs([_job(a, batch=ba), _job(a, batch=ba), _job(b, batch=bb, queue="infra")])
    s.claim_job("identity", "w")
    assert s.queued_queues() == {"identity", "infra"}
    assert s.count_queued("identity") == 1 and s.count_active_jobs() == 3
    rows = s.active_job_summary(["identity"])
    assert len(rows) == 2 and all(set(r) == {"case_id", "queue", "status", "created_at"} for r in rows)
    assert s.active_job_summary([]) == []
    assert s.active_batches(U1) == [{"case_id": a, "batch_id": ba}]
    assert s.active_batches(U2) == [{"case_id": b, "batch_id": bb}]


# ----------------------------------------------------------------------------- misc
def test_audit_log(pg_store):
    s = pg_store
    cid = _case(s)
    s.log(cid, "collector_run", "t", {"n": 1})
    s.log(cid, "report", "agent")
    s.log(None, "global", "system")
    assert [a["action"] for a in s.list_audit(cid)] == ["report", "collector_run"]
    assert s.list_audit(cid)[1]["detail"] == {"n": 1} and s.list_audit(cid)[0]["detail"] == {}
    assert len(s.list_audit()) == 3 and len(s.list_audit(limit=1)) == 1


def test_hit_rate_limit_and_count(pg_store):
    s = pg_store
    assert [s.hit_rate_limit("k", 3600, 2) for _ in range(3)] == [True, True, False]
    assert s.rate_limit_count("k", 3600) == 3 and s.rate_limit_count("other", 3600) == 0
    assert s.hit_rate_limit("k2", 86400, 1) is True


def test_purge_search_log_and_settings_roundtrip(pg_store):
    s = pg_store
    s.log_search({"user_id": U1, "target_type": "username", "target_value": "old", "outcome": "accepted"})
    with s.pool.connection() as conn:
        conn.execute("update search_log set created_at = now() - interval '100 days'")
    s.log_search({"user_id": U1, "target_type": "username", "target_value": "new", "outcome": "accepted"})
    assert s.purge_search_log(90) == 1 and [r["target_value"] for r in s.list_searches()] == ["new"]
    assert s.get_setting("scans_paused") is False and s.get_setting("nope", {"d": 1}) == {"d": 1}
    s.set_setting("scans_paused", True, "me")
    s.set_setting("cfg", {"a": [1, 2]})
    assert s.get_setting("scans_paused") is True and s.get_setting("cfg") == {"a": [1, 2]}


def test_visitor_counters_follow_the_log_trigger(pg_store):
    s = pg_store
    s.touch_session(U1, is_anonymous=True, ip_hash="h")
    s.log_search({"user_id": U1, "target_type": "username", "target_value": "a", "outcome": "accepted"})
    s.log_search({"user_id": U1, "target_type": "username", "target_value": "a", "outcome": "burst_limited"})
    sess = s.get_session(U1)
    assert sess["search_count"] == 1 and sess["refused_count"] == 1
    assert s.list_sessions(q="h")[0]["user_id"] == U1 and s.list_sessions(q="zzz") == []


def test_like_wildcards_in_search_are_literal(pg_store):
    s = pg_store
    for v in ("a_b", "axb"):
        s.log_search({"user_id": U1, "target_type": "username", "target_value": v, "outcome": "accepted"})
    assert [r["target_value"] for r in s.list_searches(q="a_b")] == ["a_b"]


def test_case_overview_counts_are_per_case(pg_store):
    s = pg_store
    cid = _case(s, title="Me")
    _case(s, U2)
    s.enqueue_jobs([_job(cid), _job(cid)])
    s.upsert_findings([_finding(cid), _finding(cid, platform="gitlab", status="not_found")], cid)
    [row] = s.case_overview(U1)
    assert set(row) == {"id", "title", "identifiers", "status", "created_at", "archived_at", "job_count", "found_count"}
    assert row["job_count"] == 2 and row["found_count"] == 1
    assert s.count_cases() == 2


# ----------------------------------------------------------------------------- auth
def _hash():
    return uuid.uuid4().hex


def test_users(pg_store):
    s = pg_store
    anon = s.create_user()
    assert anon["is_anonymous"] is True and anon["email"] is None and isinstance(anon["id"], str)
    u = s.create_user(email=" Kit@Example.COM ", anonymous=False)
    assert u["email"] == "kit@example.com" and s.get_user_by_email("KIT@example.com")["id"] == u["id"]
    assert s.get_user(u["id"])["email"] == "kit@example.com" and s.get_user("x") is None
    assert s.get_user_by_email("") is None and s.get_user_by_email("no@x.y") is None
    now = datetime.now(UTC)
    up = s.update_user(anon["id"], {"email": "New@X.io", "is_anonymous": False, "email_verified_at": now, "bogus": 1})
    assert up["email"] == "new@x.io" and up["is_anonymous"] is False and up["email_verified_at"] == now.isoformat()
    with pytest.raises(psycopg.errors.UniqueViolation):
        s.update_user(anon["id"], {"email": "kit@example.com"})
    assert s.update_user(str(uuid.uuid4()), {"email": "q@q.q"}) is None


def test_auth_sessions(pg_store):
    s = pg_store
    u = s.create_user()
    h = _hash()
    s.create_auth_session(u["id"], h, datetime.now(UTC) + timedelta(days=1))
    got = s.get_auth_session(h)
    assert got["user_id"] == u["id"] and got["is_anonymous"] is True and got["email"] is None
    assert set(got) == {"user_id", "is_anonymous", "email", "email_verified_at", "expires_at"}
    s.touch_auth_session(h)
    with s.pool.connection() as conn:
        assert conn.execute("select last_used_at from auth_sessions where token_hash = %s", [h]).fetchone()["last_used_at"]
    expired = _hash()
    s.create_auth_session(u["id"], expired, (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    assert s.get_auth_session(expired) is None and s.get_auth_session("missing") is None
    s.delete_auth_session(h)
    assert s.get_auth_session(h) is None


def test_consume_login_token_is_single_use_and_expires(pg_store):
    s = pg_store
    u = s.create_user()
    ok, old = _hash(), _hash()
    s.create_login_token(ok, "A@B.co", u["id"], datetime.now(UTC) + timedelta(minutes=15))
    s.create_login_token(old, "a@b.co", None, datetime.now(UTC) - timedelta(seconds=1))
    first = s.consume_login_token(ok)
    assert first["email"] == "a@b.co" and first["upgrade_user_id"] == u["id"] and first["used_at"]
    assert s.consume_login_token(ok) is None
    assert s.consume_login_token(old) is None and s.consume_login_token("missing") is None


def test_consume_login_token_is_atomic_under_races(pg_store):
    s = pg_store
    h = _hash()
    s.create_login_token(h, "a@b.co", None, datetime.now(UTC) + timedelta(minutes=5))
    results: list = []
    threads = [threading.Thread(target=lambda: results.append(s.consume_login_token(h))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for r in results if r) == 1


def test_deleting_a_user_drops_sessions_and_nulls_login_token_upgrade(pg_store):
    s = pg_store
    u = s.create_user()
    h, t = _hash(), _hash()
    s.create_auth_session(u["id"], h, datetime.now(UTC) + timedelta(days=1))
    s.create_login_token(t, "a@b.co", u["id"], datetime.now(UTC) + timedelta(days=1))
    with s.pool.connection() as conn:
        conn.execute("delete from users where id = %s", [u["id"]])
    assert s.get_auth_session(h) is None
    assert s.consume_login_token(t)["upgrade_user_id"] is None


def test_reassign_cases(pg_store):
    s = pg_store
    a, b = s.create_user(), s.create_user(email="x@y.zz", anonymous=False)
    c1, c2 = _case(s, a["id"]), _case(s, a["id"])
    other = _case(s, U2)
    assert s.reassign_cases(a["id"], b["id"]) == 2
    assert {c["id"] for c in s.list_cases(b["id"])} == {c1, c2} and s.list_cases(a["id"]) == []
    assert s.get_case(other)["owner_id"] == U2
    assert s.reassign_cases(a["id"], b["id"]) == 0 and s.reassign_cases("bad", b["id"]) == 0


# ----------------------------------------------------------------------------- read helpers
def test_list_case_summaries(pg_store):
    s = pg_store
    c1 = _case(s, title="one")
    time.sleep(0.01)
    c2 = _case(s, title="two")
    _case(s, U2)
    batch = str(uuid.uuid4())
    s.enqueue_jobs([_job(c1, batch=batch), _job(c1)])
    s.claim_job("identity", "w")
    s.upsert_findings([_finding(c1), _finding(c1, platform="gitlab", status="not_found")], c1)
    s.sync_correlations(c1, [_corr("a"), _corr("m", type="same_account", status="approved"),
                             _corr("same", type="same_account")])
    out = s.list_case_summaries(U1)
    assert [x["case"]["id"] for x in out] == [c2, c1]
    one, two = out[1], out[0]
    assert len(one["jobs"]) == 2 and all(set(j) == {"status", "progress", "batch_id"} for j in one["jobs"])
    assert {j["status"] for j in one["jobs"]} == {"queued", "running"}
    assert one["found_count"] == 1 and one["pending_reviews"] == 1      # same_account rows are not "pending reviews"
    assert two == {"case": two["case"], "jobs": [], "pending_reviews": 0, "found_count": 0}
    assert len(s.list_case_summaries(U1, limit=1)) == 1 and s.list_case_summaries(U2)[0]["case"]["owner_id"] == U2
    assert s.list_case_summaries("bad") == []


def test_can_read_case_and_audit_for_user(pg_store):
    s = pg_store
    mine, theirs = _case(s, U1), _case(s, U2)
    demo = s.create_case([], owner_id=None)["id"]
    s.update_case(demo, {"is_demo": True})
    assert s.can_read_case(mine, U1) and s.can_read_case(demo, U1) and s.can_read_case(demo, U2)
    assert not s.can_read_case(theirs, U1) and not s.can_read_case(str(uuid.uuid4()), U1)
    assert not s.can_read_case("bad", U1) and not s.can_read_case(mine, "bad")
    for cid in (mine, theirs, demo):
        s.log(cid, "a", "x")
    s.log(None, "global", "x")
    assert {a["case_id"] for a in s.list_audit_for_user(U1)} == {mine, demo}
    assert [a["case_id"] for a in s.list_audit_for_user(U1, case_id=mine)] == [mine]
    assert s.list_audit_for_user(U1, case_id=theirs) == [] and len(s.list_audit_for_user(U1, limit=1)) == 1
    assert s.list_audit_for_user("bad") == []


# ----------------------------------------------------------------------------- object storage through the store
def test_store_object_storage(pg_store):
    s = pg_store
    path = f"uploads/{U1}/p.png"
    s.put_object("media", path, b"\x89PNG data", "image/png")
    assert s.download_object("media", path, max_bytes=100) == b"\x89PNG data"
    with pytest.raises(ValueError):
        s.download_object("media", path, max_bytes=3)
    with pytest.raises(LookupError):
        s.download_object("media", "uploads/none.png", max_bytes=10)
    url = s.create_signed_url("media", path, 3600)
    assert url.startswith(f"https://api.test/media/media/{path}?exp=")
    with pytest.raises(LookupError):
        s.create_signed_url("media", "uploads/none.png", 60)
    assert s.delete_objects("media", [path, "uploads/none.png"]) == 1 and s.delete_objects("media", []) == 0
    with pytest.raises(LookupError):
        s.download_object("media", path, max_bytes=10)


# ----------------------------------------------------------------------------- LocalObjectStorage
@pytest.fixture
def storage(tmp_path):
    return LocalObjectStorage(tmp_path / "media", secret="s3cret", base_url="https://api.test/")


@pytest.mark.parametrize("bad", ["../x.png", "a/../../x", "/abs/x.png", "a//b", "a/./b", "", "a\\b", "a/\x00b", "a/.."])
def test_storage_rejects_unsafe_paths(storage, bad):
    with pytest.raises(ValueError):
        storage.put("media", bad, b"x")
    with pytest.raises(ValueError):
        storage.download("media", bad, max_bytes=10)
    assert verify_signed("media", bad, int(time.time()) + 60, "0" * 64, secret="s3cret") is False


@pytest.mark.parametrize("bucket", ["..", "a/b", "", "A", "../media"])
def test_storage_rejects_unsafe_buckets(storage, bucket):
    with pytest.raises(ValueError):
        storage.put(bucket, "x.png", b"x")


def test_storage_symlink_escape_is_rejected(storage, tmp_path):
    storage.put("media", "ok/x.png", b"x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope")
    (storage.root / "media" / "link").symlink_to(outside)
    with pytest.raises(ValueError):
        storage.download("media", "link/secret.txt", max_bytes=100)


def test_storage_roundtrip(storage):
    storage.put("media", "uploads/u/a.png", b"123")
    storage.put("media", "uploads/u/a.png", b"4567")           # replace
    assert storage.download("media", "uploads/u/a.png", max_bytes=10) == b"4567"
    assert storage.file_path("media", "uploads/u/a.png").is_file() and storage.file_path("media", "none") is None
    assert [p.name for p in (storage.root / "media" / "uploads" / "u").iterdir()] == ["a.png"]   # no temp files left
    assert storage.delete("media", ["uploads/u/a.png", "uploads/u/none.png"]) == 1
    assert content_type_for("x.png") == "image/png" and content_type_for("x.unknownext") == "application/octet-stream"


def test_signed_urls_verify_and_expire(storage):
    storage.put("media", "uploads/u/a b.png", b"x")
    url = storage.signed_url("media", "uploads/u/a b.png", 3600)
    base, query = url.split("?")
    assert base == "https://api.test/media/media/uploads/u/a%20b.png"
    params = dict(p.split("=") for p in query.split("&"))
    exp, sig = int(params["exp"]), params["sig"]
    assert sig == sign("media", "uploads/u/a b.png", exp, secret="s3cret") and len(sig) == 64
    assert verify_signed("media", "uploads/u/a b.png", exp, sig, secret="s3cret")
    assert verify_signed("media", "uploads/u/a b.png", str(exp), sig, secret="s3cret")
    assert not verify_signed("media", "uploads/u/a b.png", exp, sig, secret="other")
    assert not verify_signed("media", "uploads/u/other.png", exp, sig, secret="s3cret")
    assert not verify_signed("media", "uploads/u/a b.png", exp + 1, sig, secret="s3cret")
    assert not verify_signed("media", "uploads/u/a b.png", exp, "", secret="s3cret")
    assert not verify_signed("media", "uploads/u/a b.png", "soon", sig, secret="s3cret")
    assert not verify_signed("media", "uploads/u/a b.png", exp, sig, secret="s3cret", now=exp + 1)
    assert verify_signed("media", "uploads/u/a b.png", exp, sig, secret="s3cret", now=exp)
    with pytest.raises(LookupError):
        storage.signed_url("media", "uploads/u/none.png", 60)


def test_signing_needs_a_secret(tmp_path, monkeypatch):
    from sherlock_core import config
    monkeypatch.setattr(config, "INTERNAL_SECRET", "")
    with pytest.raises(RuntimeError):
        sign("media", "x.png", 1)
