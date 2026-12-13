# Plan: Sherlock as one self-hosted service (no Supabase, no Render)

**Status: implemented** (branch `single-service`). This file is kept as the design record; the current
interfaces are in `docs/CONTRACTS.md` and the deploy steps in the README.

Branch: `single-service`. Target: one Contabo VPS running `docker compose` with two containers
(`server` + `postgres`, optional `caddy`), the web app stays on Vercel.

## What changes

| Today | After |
|---|---|
| Supabase Postgres | Our own Postgres 16 container, schema in `db/migrations/*.sql`, applied by the server at startup |
| Supabase Auth (anonymous + email magic link) | Our own auth in the server: anonymous sessions + email magic link (SMTP; link logged when SMTP is not set) |
| Browser reads tables directly under RLS | Browser reads through new `GET` routes on the server, with the same ownership rule (`owner_id = me or is_demo`) |
| Supabase Realtime | Postgres `LISTEN/NOTIFY` triggers -> one listener in the server -> Server-Sent Events (`GET /events`) |
| Supabase Storage bucket `media` | Files on disk under `MEDIA_DIR` (`/data/media` in Docker), HMAC-signed URLs served by the server |
| Gateway + 3 workers on Render, woken by signed HTTP calls | ONE FastAPI process: the gateway routes + three in-process queue drainers (identity, infra, media) kicked directly |
| `render.yaml`, keepalive workflow, `Dockerfile.worker`, `Dockerfile.gateway`, `supabase/` | Removed; one `Dockerfile`, a new `docker-compose.yml`, optional `Caddyfile` |

Unchanged: modules, correlation, scoring, report, job planning/claiming semantics (`jobs.py`), limits,
the admin panel's features, the web UI. Python package names stay (`sherlock_core`, `gateway`); the
`gateway` package *is* the single server now. `MemoryStore` stays for unit tests.

## Phases (each done by one coding agent, reviewed before the next)

1. **Database + store** (Python, `packages/core`): `db/migrations/0001_init.sql`, migration runner,
   `PostgresStore`, local object storage, config. Tests against a real Postgres.
2. **Server** (Python, `services/gateway`, `services/worker` removed): auth, read routes, SSE, uploads,
   media route, in-process drainers. Tests.
3. **Web** (TypeScript, `apps/web`), in parallel with 2: `lib/data/live.ts` DataSource against the API
   below, env, sign-in flow, drop `@supabase/supabase-js`.
4. **Deploy + docs**: `Dockerfile`, `docker-compose.yml`, `Caddyfile`, `.env.example`, README, CI,
   CONTRACTS.md; remove Render/Supabase leftovers.
5. **Local end-to-end test** (planner): real Postgres + server + web dev server, run a scan.

---

## Contract 1: database

- One migration `db/migrations/0001_init.sql`: everything from `supabase/setup.sql` that is plain
  Postgres (tables, indexes, `claim_job`, `hit_rate_limit`, `touch_updated_at`, `bump_visitor_counts`,
  `purge_old_search_log`, `app_settings`, ...), WITHOUT: RLS/policies, `auth.*`, `storage.*`,
  `supabase_realtime`, grants to `anon`/`authenticated`/`service_role`. Use the LATEST definition of
  every function (setup.sql redefines `claim_job` later in the file: take the final one).
- New tables:
  - `users (id uuid pk default gen_random_uuid(), email text unique null (store lower-case),
    email_verified_at timestamptz null, is_anonymous boolean not null default true,
    created_at timestamptz not null default now())`
  - `auth_sessions (token_hash text pk, user_id uuid not null references users(id) on delete cascade,
    created_at, expires_at timestamptz not null, last_used_at timestamptz)`; index on user_id.
  - `login_tokens (token_hash text pk, email text not null, upgrade_user_id uuid null references
    users(id) on delete set null, created_at, expires_at timestamptz not null, used_at timestamptz null)`
- Realtime trigger: `notify_change()` AFTER INSERT/UPDATE/DELETE FOR EACH ROW on `cases`,
  `raw_findings`, `correlations`, `jobs`, `entities`:
  `pg_notify('sherlock_changes', json_build_object('table', TG_TABLE_NAME, 'type', TG_OP,
  'id', <row id>, 'case_id', <case_id, or id for cases>)::text)` (use NEW for insert/update, OLD for delete).
  Payload stays tiny (never the row).
- Runner `sherlock_core.db.migrate(dsn)`: table `schema_migrations(version text pk, applied_at)`,
  applies every `db/migrations/NNNN_*.sql` not yet applied, in order, each in a transaction, under
  `pg_advisory_lock` so two processes cannot race. Callable as `python -m sherlock_core.db.migrate`.
  The SQL files ship inside the package (`packages/core/sherlock_core/db/migrations/`) so the Docker
  image has them.

## Contract 2: store and storage (Python)

- `PostgresStore(dsn)` in `sherlock_core/store_pg.py`, a `Store` subclass implementing EVERY method
  with the same semantics and return shapes as `SupabaseStore` (rows are plain dicts with the DB column
  names; uuids and timestamps as strings exactly like PostgREST returned them: uuid -> str,
  timestamptz -> ISO 8601 string, jsonb -> dict/list). Sync psycopg 3 + `psycopg_pool.ConnectionPool`
  (the existing code calls the store synchronously, sometimes via `asyncio.to_thread`).
- Auth methods added to the `Store` base (implemented in `PostgresStore` and `MemoryStore`):
  `create_user(*, email=None, anonymous=True) -> Row`, `get_user(user_id)`, `get_user_by_email(email)`,
  `update_user(user_id, fields) -> Row`, `create_auth_session(user_id, token_hash, expires_at)`,
  `get_auth_session(token_hash) -> Row | None` (joined with the user: `user_id, is_anonymous, email,
  email_verified_at, expires_at`), `touch_auth_session(token_hash)`, `delete_auth_session(token_hash)`,
  `create_login_token(token_hash, email, upgrade_user_id, expires_at)`,
  `consume_login_token(token_hash) -> Row | None` (atomically marks used; None if missing, used or
  expired), `reassign_cases(from_user_id, to_user_id) -> int`.
- Read helpers for the API (implemented in both stores): `list_case_summaries(owner_id, limit=200)`
  returning `[{case, jobs: [{status, progress, batch_id}], pending_reviews, found_count}]` in ONE or a
  few queries (pending = correlations with status 'pending' and type <> 'same_account'; found =
  raw_findings with status 'found'), `can_read_case(case_id, user_id) -> bool` (owner or is_demo),
  `list_audit_for_user(user_id, case_id=None, limit=500)` (only rows whose case the user can read).
  Existing `list_findings/list_correlations/list_jobs/list_entities` are reused for the per-case reads,
  ordered `collected_at desc / priority desc / created_at desc / first_seen desc`.
- Object storage: `LocalObjectStorage(root)` in `sherlock_core/storage_local.py`; `PostgresStore`
  delegates `download_object / create_signed_url / delete_objects` to it, plus a new
  `put_object(bucket, path, data, content_type)`. Paths are validated (no `..`, no absolute paths,
  stays under root). `create_signed_url` returns
  `{PUBLIC_BASE_URL}/media/{bucket}/{path}?exp=<unix>&sig=<hex hmac-sha256(INTERNAL_SECRET, f"{bucket}/{path}:{exp}")>`;
  `verify_signed(bucket, path, exp, sig)` helper with constant-time compare.
- `get_store()`: `PostgresStore(config.DATABASE_URL)` when `DATABASE_URL` is set; otherwise raise a
  clear error (tests call `set_store(MemoryStore())`). `SupabaseStore` and the `supabase` dependency are
  removed.
- Config (`config.py`): add `DATABASE_URL`, `MEDIA_DIR` (default `./data/media`), `PUBLIC_BASE_URL`
  (e.g. `https://api.example.com`, no trailing slash), `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`,
  `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_STARTTLS` (true), `SESSION_DAYS_ANON` (365),
  `SESSION_DAYS_USER` (90), `LOGIN_TOKEN_MINUTES` (15), `QUEUES` (default `identity,infra,media`).
  Remove `SUPABASE_*`, `WORKER_URLS`, `WORKER_QUEUE`.

## Contract 3: HTTP API (server <-> web)

All existing gateway routes keep their paths and bodies. Auth header everywhere:
`Authorization: Bearer <session token>` (opaque random token, 32 bytes urlsafe; only its sha256 is
stored). The `Principal` stays `{user_id, is_anonymous, email, email_verified}`.

User object `{id, anonymous: bool, email: string|null}`.

### Auth
- `POST /auth/anonymous` -> 201 `{token, user}`: new anonymous user + session. Rate-limited per origin
  (hashed IP, e.g. 20 per 10 min).
- `GET /auth/me` -> `{id, anonymous, email}`; 401 when the token is missing/invalid/expired.
- `POST /auth/email` body `{email, redirect_to}`; Bearer optional -> 202 `{sent: true}`.
  `redirect_to` must start with an allowed origin (FRONTEND_ORIGINS + localhost:3000), else 400.
  Creates a login token (`upgrade_user_id` = caller when the caller is anonymous), sends an email
  with the link `redirect_to` + (`?` or `&`) + `login_token=<token>`. Without SMTP configured the link
  is logged at WARNING (`magic link for <email>: <url>`) so local testing works. Rate limit per email
  (5 / hour) and per origin.
- `POST /auth/verify` body `{login_token}`; Bearer optional -> 200 `{token, user}`. Single use,
  expires after LOGIN_TOKEN_MINUTES. Resolution: if a user with that email exists -> if
  `upgrade_user_id` is set and differs, move its cases to the existing user (`reassign_cases`) ->
  session for the existing user (set `email_verified_at` if empty). Else if `upgrade_user_id` is an
  anonymous user -> give it the email, `is_anonymous=false`, `email_verified_at=now()` (upgrade in
  place, cases stay). Else create a verified user. Invalid/used/expired -> 400
  `This sign-in link has expired or was already used.`
- `POST /auth/logout` -> 204, deletes the session.

### Reads (Bearer required; a case the caller cannot read is 404 `case not found`)
- `GET /cases` -> `[{case, jobs: [{status, progress, batch_id}], pending_reviews, found_count}]`
  newest first, max 200, only the caller's cases.
- `GET /cases/{id}` -> case row
- `GET /cases/{id}/findings` | `/correlations` | `/jobs` | `/entities` -> arrays of rows
- `GET /audit?case_id=` -> audit rows (max 500, newest first), only for cases the caller can read.
- Rows are the raw table rows with DB column names, exactly what PostgREST used to return, so
  `apps/web/lib/data/mappers.ts` keeps working unchanged.

### Live updates
- `GET /events?case_id=<id>` or `GET /events?scope=list` with the Bearer header (the web uses
  `fetch` + a stream reader, NOT `EventSource`, so the token never goes into a URL).
  `text/event-stream`; each event `data: {"table","type","id","row"}\n\n` where `type` is
  INSERT|UPDATE|DELETE and `row` is the current row (null for DELETE). For `case_id`, only events of
  that case, after checking the caller can read it (404 otherwise). For `scope=list`, events on
  `cases`, `jobs`, `correlations` of the caller's cases (row may be null; the web only refetches).
  A `: ping` comment every 25 s. Implementation: one `LISTEN sherlock_changes` connection per process
  (psycopg async, reconnect with backoff) feeding an in-process broker; each subscriber has a bounded
  queue (drop oldest on overflow).

### Uploads and media
- `POST /uploads` multipart field `file` (Bearer; anonymous refused with 403 when REQUIRE_SIGN_IN)
  -> 201 `{value: "storage://media/uploads/<uid>/<uuid>.<ext>"}`. Max 8 MB (413), JPEG/PNG/WebP/GIF
  checked by magic bytes (415). Never uses the original file name.
- `GET /uploads/url?value=<storage://...>` (Bearer, owner only, else 404) -> `{url}` signed for one hour.
- `GET /media/{bucket}/{path:path}?exp=&sig=` (public) -> the file with its content type, 403 on a
  bad/expired signature, 404 when missing. `Cache-Control: private, max-age=3600`.

### Removed/changed
- Worker `/wake` endpoints and HMAC wake calls are gone. `POST /cases/{id}/wake` stays (kicks the
  in-process drainers; 202). The waker dependency kicks drainers directly.
- `/health` -> `{ok, service: "sherlock", db: bool, queues: {identity: busy, ...}}`.

## Contract 4: in-process workers

- `gateway/runner.py`: the `Drainer` class from `services/worker/worker/main.py`, one per queue in
  `config.QUEUES` (with `QUEUE_PREFIX`), started in the FastAPI lifespan, drained once at startup,
  kicked after enqueue, plus a 30 s periodic kick (picks up retries and stale jobs). Graceful stop on
  shutdown. `jobs.drain` is unchanged. `WORKER_CONCURRENCY` applies per queue.

## Contract 5: web (`apps/web`)

- `DataMode` becomes `"live" | "fixtures"`. Env: only `NEXT_PUBLIC_API_URL` (+ existing
  `NEXT_PUBLIC_FIXTURES`, `NEXT_PUBLIC_REQUIRE_SIGN_IN`, `NEXT_PUBLIC_FIXTURE_REQUIRE_SIGN_IN`).
  `NEXT_PUBLIC_AUTH_PROVIDERS` / OAuth buttons are dropped (OAuth is out of scope; `signInWithGoogle`/
  `signInWithGitHub` reject with "not available").
- `lib/data/live.ts` implements `DataSource` against Contract 3: session token in `localStorage`
  (`sherlock.session`), `getSession()` creates an anonymous session when there is none or `/auth/me`
  says 401; `onSessionChange` via an in-memory emitter (+ `storage` event across tabs); on load, if
  the URL has `login_token`, call `/auth/verify` (with the current Bearer), store the new token, and
  remove the parameter from the URL with `history.replaceState`. Reads, live updates (fetch-stream
  SSE parser with reconnect + backoff, unsubscribe aborts), uploads (multipart `POST /uploads`),
  `photoUrl` (`GET /uploads/url`). Commands keep using `lib/data/gateway.ts`.
- Delete `lib/data/supabase.ts`, `@supabase/supabase-js`, Supabase env vars and texts that tell the
  user to configure Supabase; update `classifyUploadError` for the new HTTP errors (413/415/403/404).
- Fixtures mode and `/demo` unchanged.

## Contract 6: deploy

- `Dockerfile` (python:3.11-slim + uv, non-root user, `/data` volume, `uvicorn gateway.main:app
  --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips="*"`), runs migrations at startup.
- `docker-compose.yml`: `postgres:16-alpine` (volume `pgdata`, healthcheck, NOT published on the
  host), `server` (depends on healthy postgres, volume `media:/data`, `DATABASE_URL` pointing at the
  `postgres` service, port `127.0.0.1:8000:8000` by default), optional `caddy` under a compose profile
  `caddy` with a `Caddyfile` for `${API_DOMAIN}` (e.g. `sherlock-api.77-216-240-154.sslip.io`).
- `.env.example` rewritten, README "Run it locally" and "Deploy" rewritten for this setup, CI gets a
  Postgres service for the store tests.

---

## Change: email + password sign-in with JWT (replaces the magic link)

Decided after the single-service build: no email verification and no SMTP for now; an external
auth provider (Clerk) may replace this later, so keep every auth detail inside `gateway/auth.py`,
`gateway/routers/auth.py` and `apps/web/lib/data/live.ts`.

### Server
- Tokens are JWTs (PyJWT, HS256) signed with `JWT_SECRET` (new required setting; the server logs an
  error at startup when it is empty and refuses to issue tokens). Claims: `sub` (user id), `anon`
  (bool), `email` (or null), `iat`, `exp` (anonymous 365 days, accounts `SESSION_DAYS_USER`, default
  30). Stateless: logout is client-side; `POST /auth/logout` stays and answers 204.
  Verification checks signature + exp, then loads the user (cached ~60 s) so a deleted user is 401.
  Operator blocking keeps working through the existing `visitor_sessions.blocked` checks.
- Passwords: argon2id via `argon2-cffi` (`PasswordHasher` defaults), stored in `users.password_hash`.
  Rules: 8-128 characters. Emails lower-cased and validated like today.
- Routes:
  - `POST /auth/anonymous` -> 201 `{token, user}` (unchanged shape).
  - `POST /auth/register` `{email, password}`, Bearer optional -> 201 `{token, user}`. When the
    caller is anonymous the anonymous user becomes the account in place (cases stay). 409
    `An account with this email already exists.` 400 for a bad email/password (message says why).
    Emails in `ADMIN_EMAILS` are refused with 403 `This account is created on the server.`
  - `POST /auth/login` `{email, password}`, Bearer optional -> 200 `{token, user}`. When the caller is
    anonymous and owns cases, those cases move to the account (`reassign_cases`). Wrong email or
    password -> 401 `Wrong email or password.` (same message and similar timing for an unknown email:
    verify against a dummy hash).
  - `GET /auth/me` unchanged. `/auth/email`, `/auth/verify`, `login_tokens`, the mailer and the
    `SMTP_*` / `LOGIN_TOKEN_MINUTES` settings are removed.
  - Rate limits: register 10 / hour per origin; login 10 / 10 min per email and 30 / 10 min per origin.
- `Principal`: `email_verified` is dropped (or always False); the operator check becomes
  "signed-in account (not anonymous) whose email is in ADMIN_EMAILS".
- CLI `python -m gateway.manage create-user --email E [--admin]` (password from `--password` or a
  prompt with confirmation; refuses to overwrite an existing account unless `--reset-password`).
- Migration `0002_password_auth.sql`: add `users.password_hash text`; drop `login_tokens` and
  `auth_sessions`; keep `users.email_verified_at` (unused).

### Web
- `DataSource`: replace `signInWithEmail(email, redirectTo)` with `signIn(email, password)` and
  `signUp(email, password)`, both returning `Promise<SessionInfo>`; keep `signOut`. Drop the GitHub/
  Google methods. Fixture and read-only sources implement the new methods.
- Sign-in dialog: email + password, a "Create an account" / "I already have an account" switch,
  inline error with the server's message, password field with show/hide. Remove `login_token` URL
  handling and the failed-link toast.

---

## Feature: Live cameras page (public webcams + street images near any place)

A simple way to look at public webcams and street-level images near a place, without a photo
search. Nothing is stored: it is a lookup, not a case.

### Server
- Move the reusable parts of `sherlock_core/modules/geo_context.py` into plain async functions
  (e.g. `sherlock_core/geo/nearby.py`): `geocode(http, text)` (Nominatim, keep the existing 1 req/s
  lock and User-Agent), `fetch_webcams(http, lat, lon, radius_km)` and
  `fetch_street_images(http, lat, lon)`, returning the same row shapes as today (`_webcam_rows`,
  `_mapillary_images`). The modules call these; their behaviour and tests stay the same.
- Ask Windy for `include=images,urls,location,player`; add `player` (the live or day player URL, when
  the plan returns one) to each webcam row. No key or token ever appears in a response.
- New route `GET /geo/nearby` with `q=<place text>` or `lat=&lon=` (one of the two; 400 otherwise),
  optional `radius_km` (1-50, default 15). Signed-in accounts only (401 for anonymous / no token).
  Rate limit: 30 lookups / 10 min per user and 60 / 10 min per origin (429 with a plain message).
  In-memory cache 10 min keyed on the rounded point (2 decimals) + radius.
  Response:
  `{place: {label, lat, lon}, webcams: [...], webcams_status: "ok"|"none"|"unavailable"|"error",
    street_images: [...], street_status: same set, links: links_for(lat, lon),
    attribution: ["Webcams provided by windy.com", "Street-level images from Mapillary"]}`
  `unavailable` = the key is not set on this server. 404 `We could not find that place.` when the
  text does not geocode. Upstream failures never fail the whole response: that section says `error`.
- Tests with respx (no network): q and lat/lon, missing keys, upstream error per section, cache hit,
  auth, rate limit, no secrets in the body.

### Web
- New page `/cameras` titled "Live cameras", linked from the main nav ("Cameras") and the command menu.
- A place box ("A town, an area or a landmark"), a "Use my location" button (browser geolocation,
  only on click), and the existing OSM map component to pick a point. Optional radius select.
- Results: the place label and map with markers; webcam cards (thumbnail, title, city, distance,
  "Watch" opening the player in a dialog when `player` is set, otherwise "Open live view" to the
  Windy page in a new tab); a street-image grid (thumbnail, date, distance, "Open in Mapillary");
  the map links. Each section shows a plain message for none / unavailable / error.
  Show the attribution lines. Signed out: the sign-in prompt instead of the form.
- Fixture mode returns sample data so the page works in `/demo`-style fixture runs.
- Tests: the data-source call, the page states (loading, results, none, unavailable, error, signed out).
