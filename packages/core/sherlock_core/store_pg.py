"""`PostgresStore`: the `Store` on our own Postgres (psycopg 3, sync, pooled).

Rows come back as plain dicts with the column names; uuid -> str, timestamptz -> ISO 8601 str,
jsonb -> dict/list, exactly the shapes the old PostgREST store returned. Object storage is
delegated to `LocalObjectStorage` (files under MEDIA_DIR).
"""
from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from sherlock_core import config
from sherlock_core.models import now_iso
from sherlock_core.storage_local import LocalObjectStorage
from sherlock_core.store import (
    _CORR_ENGINE_FIELDS,
    USER_AGENT_MAX,
    Row,
    Store,
    _distinct_batches,
    _initial_status,
    _is_uuid,
    _search_row,
    _stale,
    _window_start,
    prepare_finding,
    safe_query,
)

# jsonb columns per table: Python dicts/lists written to them must be wrapped (lists would otherwise
# become Postgres arrays). `search_log.detail` and the text[] columns are NOT jsonb.
_JSONB = {
    "cases": {"identifiers"},
    "raw_findings": {"extra_metadata"},
    "correlations": {"entities_involved", "evidence"},
    "jobs": {"params", "result"},
    "audit_log": {"detail"},
    "app_settings": {"value"},
}
_USER_FIELDS = ("email", "email_verified_at", "is_anonymous")


def _clean(row: Row) -> Row:
    out: Row = {}
    for k, v in row.items():
        if isinstance(v, _uuid.UUID):
            v = str(v)
        elif isinstance(v, datetime):
            v = v.isoformat()
        out[k] = v
    return out


def _val(table: str, col: str, v: Any) -> Any:
    if col in _JSONB.get(table, ()) and (v is not None or (table, col) == ("app_settings", "value")):
        return Jsonb(v)
    return v


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class PostgresStore(Store):
    def __init__(self, dsn: str | None = None, *, max_size: int = 20, storage: LocalObjectStorage | None = None):
        dsn = dsn or config.DATABASE_URL
        if not dsn:
            raise RuntimeError("DATABASE_URL is not set")
        self.pool = ConnectionPool(dsn, min_size=1, max_size=max_size, open=True,
                                   kwargs={"row_factory": dict_row, "options": "-c timezone=UTC"},
                                   check=ConnectionPool.check_connection)
        self.storage = storage or LocalObjectStorage()

    def close(self) -> None:
        self.pool.close()

    # ---- helpers
    def _all(self, query: str | sql.Composable, params: Any = None) -> list[Row]:
        with self.pool.connection() as conn:
            return [_clean(r) for r in conn.execute(query, params).fetchall()]

    def _one(self, query: str | sql.Composable, params: Any = None) -> Row | None:
        rows = self._all(query, params)
        return rows[0] if rows else None

    @staticmethod
    def _insert_q(table: str, cols: list[str], *, conflict: tuple[str, ...] = (), update: list[str] | None = None,
                  ignore: bool = False) -> sql.Composed:
        q = sql.SQL("insert into {} ({}) values ({})").format(
            sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, cols)),
            sql.SQL(", ").join([sql.Placeholder()] * len(cols)))
        if conflict:
            target = sql.SQL(" on conflict ({}) ").format(sql.SQL(", ").join(map(sql.Identifier, conflict)))
            if ignore or not update:
                q += target + sql.SQL("do nothing")
            else:
                q += target + sql.SQL("do update set ") + sql.SQL(", ").join(
                    sql.SQL("{0} = excluded.{0}").format(sql.Identifier(c)) for c in update)
        return q + sql.SQL(" returning *")

    def _insert(self, table: str, row: Row, **kw: Any) -> Row | None:
        cols = list(row)
        return self._one(self._insert_q(table, cols, **kw), [_val(table, c, row[c]) for c in cols])

    def _update(self, table: str, key: str, value: Any, fields: Row, extra: str = "") -> Row | None:
        if not fields:
            return self._one(sql.SQL("select * from {} where {} = %s").format(sql.Identifier(table), sql.Identifier(key)),
                             [value])
        sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(c)) for c in fields)
        q = sql.SQL("update {} set {} where {} = %s ").format(sql.Identifier(table), sets, sql.Identifier(key))
        return self._one(q + sql.SQL(extra) + sql.SQL(" returning *"),
                         [*(_val(table, c, v) for c, v in fields.items()), value])

    # ---- cases
    def create_case(self, identifiers, *, owner_id=None, title=None, tags=None):
        row = {"identifiers": identifiers, "owner_id": owner_id, "title": title, "tags": tags or []}
        created = self._insert("cases", row)
        assert created is not None
        return created

    def get_case(self, case_id):
        if not _is_uuid(case_id):
            return None
        return self._one("select * from cases where id = %s", [case_id])

    def list_cases(self, owner_id):
        if owner_id:
            return self._all("select * from cases where owner_id = %s order by created_at desc", [owner_id])
        return self._all("select * from cases where owner_id is null order by created_at desc")

    def update_case(self, case_id, fields):
        if not _is_uuid(case_id):
            return None
        return self._update("cases", "id", case_id, fields)

    def delete_case(self, case_id):
        if not _is_uuid(case_id):
            return
        with self.pool.connection() as conn:
            conn.execute("delete from cases where id = %s", [case_id])
        self.detach_case_searches(case_id)

    # ---- findings
    def upsert_findings(self, findings, case_id, job_id=None):
        if not findings:
            return []
        dedup: dict[str, Row] = {}
        for f in findings:
            row = prepare_finding(f, case_id, job_id)
            dedup[row["finding_key"]] = row
        out: list[Row] = []
        with self.pool.connection() as conn:
            for row in dedup.values():
                cols = list(row)
                q = self._insert_q("raw_findings", cols, conflict=("case_id", "finding_key"),
                                   update=[c for c in cols if c not in ("case_id", "finding_key")])
                res = conn.execute(q, [_val("raw_findings", c, row[c]) for c in cols]).fetchone()
                if res:
                    out.append(_clean(res))
        return out

    def list_findings(self, case_id, *, status=None, curated=None):
        if not _is_uuid(case_id):
            return []
        where, params = ["case_id = %s"], [case_id]
        if status:
            where.append("status = %s")
            params.append(status)
        if curated is not None:
            where.append("curated = %s")
            params.append(curated)
        return self._all(f"select * from raw_findings where {' and '.join(where)} order by collected_at", params)

    def set_curated(self, finding_id, curated):
        if not _is_uuid(finding_id):
            return None
        return self._update("raw_findings", "id", finding_id, {"curated": curated})

    def get_finding(self, finding_id):
        if not _is_uuid(finding_id):
            return None
        return self._one("select * from raw_findings where id = %s", [finding_id])

    # ---- correlations
    def sync_correlations(self, case_id, corrs):
        existing = {r["corr_key"]: r for r in self.list_correlations(case_id)}
        wanted = {c["corr_key"]: c for c in corrs}
        with self.pool.connection() as conn:
            for k, c in wanted.items():
                if k not in existing:
                    row = {**{f: c.get(f) for f in _CORR_ENGINE_FIELDS}, **_initial_status(c),
                           "corr_key": k, "case_id": case_id}
                    cols = list(row)
                    conn.execute(self._insert_q("correlations", cols), [_val("correlations", x, row[x]) for x in cols])
                else:
                    old = existing[k]
                    if any(old.get(f) != c.get(f) for f in _CORR_ENGINE_FIELDS):
                        fields = {f: c.get(f) for f in _CORR_ENGINE_FIELDS}
                        sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(f)) for f in fields)
                        conn.execute(sql.SQL("update correlations set {} where id = %s").format(sets),
                                     [*(_val("correlations", f, v) for f, v in fields.items()), old["id"]])
            stale = [r["id"] for k, r in existing.items() if _stale(k, r, wanted)]
            if stale:
                conn.execute("delete from correlations where id = any(%s::uuid[])", [stale])
        return self.list_correlations(case_id)

    def insert_correlation(self, corr, case_id):
        row = self._insert("correlations", {**corr, "case_id": case_id})
        assert row is not None
        return row

    def list_correlations(self, case_id, *, status=None):
        if not _is_uuid(case_id):
            return []
        if status:
            return self._all("select * from correlations where case_id = %s and status = %s order by priority desc",
                             [case_id, status])
        return self._all("select * from correlations where case_id = %s order by priority desc", [case_id])

    def set_correlation_status(self, correlation_id, status, note=None):
        if not _is_uuid(correlation_id):
            return None
        upd: Row = {"status": status, "reviewed_at": None if status == "pending" else now_iso()}
        if note is not None:
            upd["review_note"] = note
        return self._update("correlations", "id", correlation_id, upd)

    def get_correlation(self, correlation_id):
        if not _is_uuid(correlation_id):
            return None
        return self._one("select * from correlations where id = %s", [correlation_id])

    # ---- entities
    def upsert_entities(self, case_id, entities):
        if not entities:
            return
        with self.pool.connection() as conn:
            for e in entities:
                row = {**e, "case_id": case_id}
                cols = list(row)
                conn.execute(self._insert_q("entities", cols, conflict=("case_id", "kind", "value"), ignore=True),
                             [row[c] for c in cols])

    def list_entities(self, case_id):
        if not _is_uuid(case_id):
            return []
        return self._all("select * from entities where case_id = %s order by first_seen", [case_id])

    def mark_entity_scanned(self, case_id, kind, value):
        if not _is_uuid(case_id):
            return
        with self.pool.connection() as conn:
            conn.execute("update entities set scanned = true where case_id = %s and kind = %s and value = %s",
                         [case_id, kind, value])

    # ---- jobs
    def enqueue_jobs(self, jobs):
        out: list[Row] = []
        with self.pool.connection() as conn:
            for j in jobs:
                cols = list(j)
                res = conn.execute(self._insert_q("jobs", cols), [_val("jobs", c, j[c]) for c in cols]).fetchone()
                if res:
                    out.append(_clean(res))
        return out

    def claim_job(self, queue, worker, exclude_modules=()):
        return self._one("select * from claim_job(%s, %s, %s, %s::text[])",
                         [queue, worker, config.JOB_STALE_SECONDS, sorted(set(exclude_modules))])

    def heartbeat(self, job_id, progress=None, note=None):
        upd: Row = {"heartbeat_at": now_iso()}
        if progress is not None:
            upd["progress"] = max(0, min(100, int(progress)))
        if note is not None:
            upd["progress_note"] = note
        if _is_uuid(job_id):
            self._update("jobs", "id", job_id, upd, extra="and status = 'running'")

    def complete_job(self, job_id, result):
        if _is_uuid(job_id):
            self._update("jobs", "id", job_id, {"status": "succeeded", "progress": 100, "result": result,
                                                "finished_at": now_iso(), "locked_by": None})

    def fail_job(self, job_id, error, *, retry=True, delay_s=15):
        job = self.get_job(job_id)
        if not job:
            return None
        if retry and job["attempts"] < job["max_attempts"]:
            upd: Row = {
                "status": "queued", "error": error[:2000], "locked_by": None,
                "run_after": (datetime.now(UTC) + timedelta(seconds=delay_s * job["attempts"])).isoformat(),
            }
        else:
            upd = {"status": "failed", "error": error[:2000], "finished_at": now_iso(), "locked_by": None}
        return self._update("jobs", "id", job_id, upd)

    def get_job(self, job_id):
        if not _is_uuid(job_id):
            return None
        return self._one("select * from jobs where id = %s", [job_id])

    def cancel_job(self, job_id):
        if not _is_uuid(job_id):
            return None
        self._update("jobs", "id", job_id, {"status": "cancelled", "finished_at": now_iso(), "locked_by": None},
                     extra="and status in ('queued', 'running')")
        return self.get_job(job_id)

    def list_jobs(self, case_id, *, active_only=False):
        if not _is_uuid(case_id):
            return []
        extra = " and status in ('queued', 'running')" if active_only else ""
        return self._all(f"select * from jobs where case_id = %s{extra} order by created_at desc", [case_id])

    def cancel_batch(self, case_id, batch_id):
        if not (_is_uuid(case_id) and _is_uuid(batch_id)):
            return []
        return self._all("update jobs set status = 'cancelled', finished_at = now(), locked_by = null "
                         "where case_id = %s and batch_id = %s and status in ('queued', 'running') returning *",
                         [case_id, batch_id])

    def active_batches(self, owner_id):
        if not _is_uuid(owner_id):
            return []
        rows = self._all("select j.case_id, j.batch_id from jobs j join cases c on c.id = j.case_id "
                         "where c.owner_id = %s and j.status in ('queued', 'running') "
                         "order by j.created_at limit 500", [owner_id])
        return _distinct_batches(rows)

    def count_queued(self, queue):
        row = self._one("select count(*) as n from jobs where queue = %s and status = 'queued'", [queue])
        return int(row["n"]) if row else 0

    def active_job_summary(self, queues):
        if not queues:
            return []
        return self._all("select case_id, queue, status, created_at from jobs "
                         "where queue = any(%s) and status in ('queued', 'running') "
                         "order by created_at limit 2000", [list(queues)])

    def queued_queues(self):
        return {r["queue"] for r in self._all("select distinct queue from jobs where status = 'queued'")}

    # ---- misc
    def log(self, case_id, action, actor, detail=None):
        self._insert("audit_log", {"case_id": case_id, "action": action, "actor": actor, "detail": detail or {}})

    def list_audit(self, case_id=None, limit=200):
        if case_id:
            if not _is_uuid(case_id):
                return []
            return self._all("select * from audit_log where case_id = %s order by created_at desc, id desc limit %s",
                             [case_id, limit])
        return self._all("select * from audit_log order by created_at desc, id desc limit %s", [limit])

    def hit_rate_limit(self, key, window_s, limit):
        row = self._one("select hit_rate_limit(%s, %s, %s) as ok", [key, window_s, limit])
        return bool(row and row["ok"])

    def rate_limit_count(self, key, window_s):
        row = self._one("select count from rate_limits where key = %s and window_start = %s",
                        [key, _window_start(window_s)])
        return int(row["count"]) if row else 0

    # ---- operator panel
    def touch_session(self, user_id, *, is_anonymous, email=None, ip_hash=None, country=None, user_agent=None):
        row: Row = {"user_id": user_id, "is_anonymous": is_anonymous, "email": email, "last_seen": now_iso()}
        for k, v in (("ip_hash", ip_hash), ("country", country),
                     ("user_agent", user_agent[:USER_AGENT_MAX] if user_agent else None)):
            if v is not None:
                row[k] = v
        self._insert("visitor_sessions", row, conflict=("user_id",), update=[c for c in row if c != "user_id"])

    def get_session(self, user_id):
        if not _is_uuid(user_id):
            return None
        return self._one("select * from visitor_sessions where user_id = %s", [user_id])

    def list_sessions(self, *, q=None, blocked=None, user_ids=None, active_since=None, limit=50, offset=0):
        where: list[str] = []
        params: list[Any] = []
        q = safe_query(q)
        if q:
            ors = ["email ilike %s escape '\\'", "ip_hash = %s"]
            params += [_like(q), q]
            if _is_uuid(q):
                ors.append("user_id = %s")
                params.append(q)
            where.append("(" + " or ".join(ors) + ")")
        if blocked is not None:
            where.append("blocked = %s")
            params.append(blocked)
        if user_ids is not None:
            ids = [u for u in user_ids if _is_uuid(u)]
            if not ids:
                return []
            where.append("user_id = any(%s::uuid[])")
            params.append(ids)
        if active_since:
            where.append("last_seen >= %s")
            params.append(active_since)
        clause = f" where {' and '.join(where)}" if where else ""
        return self._all(f"select * from visitor_sessions{clause} order by last_seen desc limit %s offset %s",
                         [*params, limit, offset])

    def set_session_blocked(self, user_id, blocked, reason=None):
        if not _is_uuid(user_id):
            return None
        upd: Row = ({"blocked": True, "blocked_at": now_iso(), "blocked_reason": reason} if blocked
                    else {"blocked": False, "blocked_at": None, "blocked_reason": None})
        return self._update("visitor_sessions", "user_id", user_id, upd)

    def log_search(self, row):
        # visitor counters are kept by the trg_search_log_counts trigger
        out = self._insert("search_log", _search_row(row))
        assert out is not None
        return out

    def list_searches(self, *, since=None, outcome=None, target_type=None, q=None, user_id=None,
                      before_id=None, limit=50):
        where: list[str] = []
        params: list[Any] = []
        for clause, value in (("created_at >= %s", since), ("outcome = %s", outcome), ("target_type = %s", target_type)):
            if value:
                where.append(clause)
                params.append(value)
        q = safe_query(q)
        if q:
            where.append("target_value ilike %s escape '\\'")
            params.append(_like(q))
        if user_id:
            if not _is_uuid(user_id):
                return []
            where.append("user_id = %s")
            params.append(user_id)
        if before_id is not None:
            where.append("id < %s")
            params.append(before_id)
        clause = f" where {' and '.join(where)}" if where else ""
        return self._all(f"select * from search_log{clause} order by id desc limit %s", [*params, limit])

    def detach_case_searches(self, case_id):
        if _is_uuid(case_id):
            with self.pool.connection() as conn:
                conn.execute("update search_log set case_id = null where case_id = %s", [case_id])

    def purge_search_log(self, days=90):
        row = self._one("select purge_old_search_log(%s) as n", [days])
        return int(row["n"] or 0) if row else 0

    def get_setting(self, key, default=None):
        row = self._one("select value from app_settings where key = %s", [key])
        return default if row is None or row.get("value") is None else row["value"]

    def set_setting(self, key, value, updated_by=None):
        self._insert("app_settings", {"key": key, "value": value, "updated_at": now_iso(), "updated_by": updated_by},
                     conflict=("key",), update=["value", "updated_at", "updated_by"])

    def case_overview(self, owner_id):
        if not _is_uuid(owner_id):
            return []
        return self._all(
            "select c.id, c.title, c.identifiers, c.status, c.created_at, c.archived_at, "
            "(select count(*) from jobs j where j.case_id = c.id)::int as job_count, "
            "(select count(*) from raw_findings f where f.case_id = c.id and f.status = 'found')::int as found_count "
            "from cases c where c.owner_id = %s order by c.created_at desc", [owner_id])

    def count_cases(self):
        row = self._one("select count(*) as n from cases where not is_demo")
        return int(row["n"]) if row else 0

    def count_active_jobs(self):
        row = self._one("select count(*) as n from jobs where status in ('queued', 'running')")
        return int(row["n"]) if row else 0

    # ---- accounts and sessions
    def create_user(self, *, email=None, anonymous=True):
        row = self._insert("users", {"email": email.strip().lower() if email else None, "is_anonymous": anonymous})
        assert row is not None
        return row

    def get_user(self, user_id):
        if not _is_uuid(user_id):
            return None
        return self._one("select * from users where id = %s", [user_id])

    def get_user_by_email(self, email):
        email = (email or "").strip().lower()
        return self._one("select * from users where email = %s", [email]) if email else None

    def update_user(self, user_id, fields):
        if not _is_uuid(user_id):
            return None
        fields = {k: v for k, v in fields.items() if k in _USER_FIELDS}
        if fields.get("email"):
            fields["email"] = fields["email"].strip().lower()
        return self._update("users", "id", user_id, fields)

    def create_auth_session(self, user_id, token_hash, expires_at):
        row = self._insert("auth_sessions", {"token_hash": token_hash, "user_id": user_id, "expires_at": expires_at})
        assert row is not None
        return row

    def get_auth_session(self, token_hash):
        return self._one(
            "select s.user_id, u.is_anonymous, u.email, u.email_verified_at, s.expires_at "
            "from auth_sessions s join users u on u.id = s.user_id "
            "where s.token_hash = %s and s.expires_at > now()", [token_hash])

    def touch_auth_session(self, token_hash):
        with self.pool.connection() as conn:
            conn.execute("update auth_sessions set last_used_at = now() where token_hash = %s", [token_hash])

    def delete_auth_session(self, token_hash):
        with self.pool.connection() as conn:
            conn.execute("delete from auth_sessions where token_hash = %s", [token_hash])

    def create_login_token(self, token_hash, email, upgrade_user_id, expires_at):
        row = self._insert("login_tokens", {"token_hash": token_hash, "email": email.strip().lower(),
                                            "upgrade_user_id": upgrade_user_id, "expires_at": expires_at})
        assert row is not None
        return row

    def consume_login_token(self, token_hash):
        return self._one("update login_tokens set used_at = now() "
                         "where token_hash = %s and used_at is null and expires_at > now() returning *", [token_hash])

    def reassign_cases(self, from_user_id, to_user_id):
        if not (_is_uuid(from_user_id) and _is_uuid(to_user_id)):
            return 0
        with self.pool.connection() as conn:
            return conn.execute("update cases set owner_id = %s where owner_id = %s",
                                [to_user_id, from_user_id]).rowcount

    # ---- read helpers for the HTTP API
    def list_case_summaries(self, owner_id, limit=200):
        if not _is_uuid(owner_id):
            return []
        cases = self._all("select * from cases where owner_id = %s order by created_at desc limit %s",
                          [owner_id, limit])
        if not cases:
            return []
        ids = [c["id"] for c in cases]
        jobs: dict[str, list[Row]] = {}
        for r in self._all("select case_id, status, progress, batch_id from jobs "
                           "where case_id = any(%s::uuid[]) order by created_at desc", [ids]):
            jobs.setdefault(r["case_id"], []).append({k: r[k] for k in ("status", "progress", "batch_id")})
        pending = {r["case_id"]: r["n"] for r in self._all(
            "select case_id, count(*)::int as n from correlations where case_id = any(%s::uuid[]) "
            "and status = 'pending' and type <> 'same_account' group by case_id", [ids])}
        found = {r["case_id"]: r["n"] for r in self._all(
            "select case_id, count(*)::int as n from raw_findings where case_id = any(%s::uuid[]) "
            "and status = 'found' group by case_id", [ids])}
        return [{"case": c, "jobs": jobs.get(c["id"], []), "pending_reviews": pending.get(c["id"], 0),
                 "found_count": found.get(c["id"], 0)} for c in cases]

    def can_read_case(self, case_id, user_id):
        if not (_is_uuid(case_id) and _is_uuid(user_id)):
            return False
        return self._one("select 1 as ok from cases where id = %s and (is_demo or owner_id = %s)",
                         [case_id, user_id]) is not None

    def list_audit_for_user(self, user_id, case_id=None, limit=500):
        if not _is_uuid(user_id) or (case_id is not None and not _is_uuid(case_id)):
            return []
        extra = " and a.case_id = %s" if case_id else ""
        return self._all(
            "select a.* from audit_log a join cases c on c.id = a.case_id "
            f"where (c.is_demo or c.owner_id = %s){extra} order by a.created_at desc, a.id desc limit %s",
            [user_id, *([case_id] if case_id else []), limit])

    # ---- object storage
    def put_object(self, bucket, path, data, content_type="application/octet-stream"):
        self.storage.put(bucket, path, data)

    def download_object(self, bucket, path, *, max_bytes):
        return self.storage.download(bucket, path, max_bytes=max_bytes)

    def create_signed_url(self, bucket, path, expires_s):
        return self.storage.signed_url(bucket, path, expires_s)

    def delete_objects(self, bucket, paths):
        return self.storage.delete(bucket, list(paths)) if paths else 0
