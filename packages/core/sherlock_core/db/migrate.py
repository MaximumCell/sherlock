"""Apply `migrations/NNNN_*.sql` to a Postgres database: `python -m sherlock_core.db.migrate`.

Each file runs once, in order, in its own transaction, and is recorded in `schema_migrations`.
A session-level advisory lock makes concurrent runners (two containers starting together) take
turns instead of racing.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

import psycopg

log = logging.getLogger("sherlock.db.migrate")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LOCK_KEY = 7_262_511_001  # arbitrary, fixed: "sherlock migrations"
_NAME = re.compile(r"^(\d{4})_.+\.sql$")


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(p for p in directory.iterdir() if _NAME.match(p.name))


def migrate(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every pending migration. Returns the versions applied by this call."""
    applied: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("select pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            conn.execute("create table if not exists schema_migrations ("
                         "version text primary key, applied_at timestamptz not null default now())")
            done = {r[0] for r in conn.execute("select version from schema_migrations")}
            for path in migration_files(directory):
                if path.stem in done:
                    continue
                log.info("applying migration %s", path.stem)
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("insert into schema_migrations (version) values (%s)", (path.stem,))
                applied.append(path.stem)
        finally:
            conn.execute("select pg_advisory_unlock(%s)", (LOCK_KEY,))
    return applied


def main() -> int:
    from sherlock_core import config

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not config.DATABASE_URL:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    applied = migrate(config.DATABASE_URL)
    print(f"applied: {', '.join(applied)}" if applied else "database is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
