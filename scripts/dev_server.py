"""Run the Sherlock server locally without Docker.

Starts an embedded Postgres (pgserver, data kept in ./data/pg), points the server at it and runs
uvicorn on port 8000. Ctrl-C stops both. DATABASE_URL is always the embedded database; other
values from .env (and the environment) win over the defaults below.

    uv run python scripts/dev_server.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")          # before the server's config module reads the environment
    os.chdir(ROOT)

    import pgserver
    import uvicorn

    pg_dir = ROOT / "data" / "pg"
    pg_dir.mkdir(parents=True, exist_ok=True)
    server = pgserver.get_server(pg_dir, cleanup_mode="stop")      # data persists, process stops on exit
    try:
        os.environ["DATABASE_URL"] = server.get_uri()               # always the embedded one
        os.environ.setdefault("INTERNAL_SECRET", "dev-secret-change-me")
        os.environ.setdefault("JWT_SECRET", "dev-jwt-secret-change-me-0123456789abcdef")   # dev only
        os.environ.setdefault("PUBLIC_BASE_URL", "http://localhost:8000")
        os.environ.setdefault("MEDIA_DIR", str(ROOT / "data" / "media"))
        print(f"Postgres: {pg_dir}   Server: http://localhost:8000   (Ctrl-C to stop)", flush=True)
        uvicorn.run("gateway.main:app", host="127.0.0.1", port=8000, reload=False)
    finally:
        server.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
