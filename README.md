# Sherlock

**An OSINT investigation platform that keeps the facts in code and a human in the loop.** Give it a username, email, domain, IP, image, phone number, wallet address or a person's name. Deterministic collectors gather public data, a rule engine links it with confidence scores and evidence, and a person approves or rejects every link before it counts.

It is one server (FastAPI) plus its own Postgres, which you run on a single machine with Docker; the web app is a static-friendly Next.js app that can sit on Vercel.

![Case overview with exposure score](apps/web/docs/screenshots/overview.png)

| Entity graph | Review queue | Name search |
|---|---|---|
| ![Graph](apps/web/docs/screenshots/graph.png) | ![Review](apps/web/docs/screenshots/review.png) | ![People](apps/web/docs/screenshots/people.png) |

The screenshots show the bundled demo case. Every person, handle and address in it is fictional.

## Responsible use

Sherlock is for **self-exposure checks, security research and authorised investigations**.

- Public data only. Breach results are exposure metadata (breach name, date, data categories), never records or passwords.
- Running a search requires a free signed-in account (the live demo does not); every search is written to the audit log.
- Every search is logged (what was searched, when, and an anonymised origin, never an IP address) and the log is kept for 90 days. To prevent misuse the operator can review searches and their results, read-only; each review is recorded in that case's history.
- It does not look up who owns a phone number or national ID, does not do face recognition, and does not collect home addresses or family relationships. People-search and data-broker sites are excluded from results.
- Correlations are confidence scores with evidence, never statements of fact, and nothing is treated as confirmed until a person approves it.

## Architecture

```mermaid
flowchart LR
    B["Browser<br/>(Next.js on Vercel)"] -->|"HTTPS: reads, commands,<br/>Bearer session token"| S
    S -. "SSE /events (live updates)" .-> B
    subgraph S ["Server (FastAPI, one process)"]
        direction TB
        API["API + auth + uploads"]
        Q["3 in-process queues:<br/>identity, infra, media"]
    end
    S -->|"SQL, LISTEN/NOTIFY"| D[("Postgres 16")]
    Q --> P["Public sources"]
```

| Part | Where | Role |
|---|---|---|
| `apps/web` | Vercel | Next.js 16 app. Talks only to the server (`NEXT_PUBLIC_API_URL`). |
| `services/gateway` | your server (Docker) | The whole backend: sign-in, reads, commands, live updates (SSE), photo uploads, and the three job queues running in-process. Runs the database migrations at startup. |
| `packages/core` | shared library | Models, Postgres store, module registry, correlation engine, scoring, name resolution, SQL migrations. |
| Postgres 16 | your server (Docker) | All state: cases, findings, jobs, sessions. |

### One server

Everything the backend does runs in one process next to one Postgres, so there is nothing to wake, sync or keep alive:

- **Jobs still live in Postgres, not in memory.** The queues claim them with `FOR UPDATE SKIP LOCKED`, heartbeat while running, and retry up to three times. A job whose process crashed or restarted is requeued by the next claim, so the server can be restarted at any time.
- **Live updates come from Postgres.** Row changes fire `NOTIFY`; the server listens once and streams them to browsers over Server-Sent Events.
- **Sign-in is the server's own.** Anonymous sessions for browsing and the demo, email + password accounts to sign in and search (argon2id hashes, signed JWT bearer tokens, no email is sent). Set `JWT_SECRET`.
- **Photos are files on disk** (`/data/media` in Docker), served through signed, expiring links.
- **Every visitor is isolated.** A session only reads its own cases. Searches are limited per account (one unfinished search at a time, 3 per 10 minutes), per network (5 per 10 minutes, 30 a day, by hashed IP) and globally per day, and refused with a 503 while a queue is backed up.
- **Each queue runs a few jobs at once.** Up to 3 jobs per queue (`WORKER_CONCURRENCY`; most wait on the network), never two memory-heavy ones (WhatsMyName, user-scanner) together in a queue, claimed round-robin across searches so one visitor's 19 jobs cannot hold up everyone else.

## How an investigation works

1. **Create a case** with one or more targets.
2. **Modules run as jobs**, one per data source, so one failing source never loses the rest.
3. **Findings are stored** under a stable key, so rescans update rows instead of duplicating them.
4. **The correlation engine** turns findings into typed facts and links them: shared email, shared link, cross-platform handle reference, matching bio, matching display name, breach overlap, matching profile picture (perceptual hash).
5. **You review** each link. Decisions survive rescans, and a rejected link is not proposed again.
6. **Pivot suggestions** offer newly discovered emails and handles as the next scan. Nothing runs without you starting it.
7. **Exposure score** (0 to 100) and the Markdown report are built from reviewed data, with a remediation step for each factor.

**Name search** adds one step: results from several sources are clustered into distinct people, each with a score and the reasons behind it, and you pick the right person before anything else happens.

## Data sources

38 modules, each a small class registered in a plugin registry (`packages/core/sherlock_core/modules`).

| Target | Sources |
|---|---|
| Username | WhatsMyName dataset (690 sites, own async engine; only rules that pass the rule health check run), user-scanner checks for ~70 well-known platforms (Instagram, Facebook, TikTok, Threads, LinkedIn, Snapchat, X, YouTube...; the full 2,500-site sweep with `USER_SCANNER_USERNAMES=1`), GitHub, profile data from Bluesky, Mastodon, GitLab, Keybase, Hacker News, DEV, Docker Hub, npm, Codeberg, Lichess, Chess.com, Codeforces, Hugging Face, public activity-time fingerprint |
| Email | Gravatar, GitHub commits, breach exposure (XposedOrNot, LeakCheck), infostealer exposure (Hudson Rock), account sweep |
| Domain / IP | Certificate transparency (crt.sh), RDAP, DNS records with SPF and DMARC checks, Shodan InternetDB, Wayback Machine, RIPEstat |
| Image (link or uploaded photo) | Metadata and perceptual hash, Google Lens via SerpApi (needs `SERPAPI_KEY`), ready-made search links, photo location check: sun position, weather (Open-Meteo), coarse place name (OpenStreetMap Nominatim), public webcams nearby (needs `WINDY_WEBCAMS_KEY`), street-level images (needs `MAPILLARY_TOKEN`) |
| Phone | Region, carrier and line type only |
| Wallet | Bitcoin and EVM balance and transaction summary |
| Name | OpenAlex, ORCID, Wikidata, GitHub user search, web search, UK Companies House (needs `COMPANIES_HOUSE_API_KEY`) |

Modules that need a missing key report themselves unavailable and are skipped. `GET /modules` and the Modules page list the live catalogue.

## Run it locally

Requirements: [uv](https://docs.astral.sh/uv/) and Node 22. No Docker and no external database needed: the dev script starts an embedded Postgres.

```bash
# 1. Backend (embedded Postgres in ./data/pg, server on http://localhost:8000)
uv sync
cp .env.example .env            # optional: module keys, ADMIN_EMAILS, JWT_SECRET (the dev script has a default)
uv run python scripts/dev_server.py

# 2. Web app (second terminal)
cd apps/web
cp .env.example .env.local      # NEXT_PUBLIC_API_URL=http://localhost:8000
npm install && npm run dev
```

Data (database and uploaded photos) stays in `./data` between runs; delete the folder to start fresh. Create an account in the app's sign-in dialog; the operator account is made with the CLI (see Operator panel).

To look at the app with no backend at all:

```bash
cd apps/web && NEXT_PUBLIC_FIXTURES=1 npm run dev
```

Fixture mode needs no account. Add `?signin=required` to any URL to see the signed-out "sign in to search" flow, and search the usernames `demo-busy`, `demo-limit`, `demo-running` or `demo-queued` to see the refusals and the waiting state.

## Tests

```bash
uv sync && uv run pytest         # backend tests, offline (recorded responses); the Postgres tests use an embedded Postgres
uv run ruff check .
cd apps/web && npm run lint && npm run typecheck && npm test
```

Set `TEST_DATABASE_URL` to run the Postgres tests against a database you provide (CI does). CI runs all of this on every pull request.

## Deploy on your own server

These steps assume a Linux x86_64 VPS (for example a Contabo box at `77.216.240.154`) and a web app on Vercel. The compose file runs Postgres and the server; the server is published only on `127.0.0.1:8000`, so it never takes ports 80/443 from whatever already runs there.

1. **Install Docker** with the compose plugin ([docs.docker.com/engine/install](https://docs.docker.com/engine/install/)).
2. **Clone and configure:**
   ```bash
   git clone <this repo> sherlock && cd sherlock
   cp .env.example .env
   python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # use for INTERNAL_SECRET (and one for POSTGRES_PASSWORD)
   ```
   Fill in `.env`: `POSTGRES_PASSWORD`, `INTERNAL_SECRET`, `PUBLIC_BASE_URL` (the public https address of the API, e.g. `https://sherlock-api.77-216-240-154.sslip.io`), `FRONTEND_ORIGINS` (your Vercel URL), `JWT_SECRET` (another `secrets.token_urlsafe(48)`; the server refuses to sign anyone in without it). Set `ADMIN_EMAILS` to your email for the operator panel.
3. **Start it:**
   ```bash
   docker compose up -d --build
   curl localhost:8000/health        # {"ok":true,...,"db":true,...}
   ```
4. **Put HTTPS in front of it**, either way:
   - **A. You already have a reverse proxy** on 80/443 (on the Contabo box it is Caddy). Add a site block for the API host to its Caddyfile; [sslip.io](https://sslip.io) names need no DNS setup (`sherlock-api.77-216-240-154.sslip.io` resolves to the server):
     ```
     sherlock-api.77-216-240-154.sslip.io {
         request_body {
             max_size 10MB
         }
         reverse_proxy 127.0.0.1:8000 {
             flush_interval -1
         }
     }
     ```
     Then `caddy reload` (or restart its container). `flush_interval -1` keeps the live-update stream (`/events`) unbuffered and `max_size` allows photo uploads. If that Caddy itself runs in Docker, `127.0.0.1` is the Caddy container, not the host: join the `server` container to Caddy's Docker network and use `reverse_proxy server:8000` (or use `host.docker.internal:8000` / the host's IP). With nginx instead: `proxy_buffering off; proxy_read_timeout 1h;` on `/events`, `client_max_body_size 10m`, and pass `X-Forwarded-For` / `X-Forwarded-Proto`.
   - **B. Nothing is using 80/443:** set `API_DOMAIN` in `.env` to a name that points at the server and run `docker compose --profile caddy up -d`. The bundled [`Caddyfile`](Caddyfile) gets a certificate automatically and already handles streaming and upload size.
5. **Vercel:** root directory `apps/web`, environment variable `NEXT_PUBLIC_API_URL=https://<your api host>`, then redeploy. On the server, `FRONTEND_ORIGINS` must contain the Vercel URL exactly (scheme and host, no trailing slash), or the browser's requests are blocked and sign-in links are refused.

**Backups.** Two things hold data: the database and the uploaded photos.

```bash
docker compose exec -T postgres pg_dump -U sherlock sherlock | gzip > sherlock-$(date +%F).sql.gz
docker run --rm -v sherlock_media:/data -v "$PWD":/backup alpine tar czf /backup/media-$(date +%F).tgz -C /data .
```

(The volume is named `<project>_media`; check with `docker volume ls`. Restore with `gunzip -c dump.sql.gz | docker compose exec -T postgres psql -U sherlock sherlock` and untar into the volume.)

**Updating:** `git pull && docker compose up -d --build`. Database migrations run when the server starts. Logs: `docker compose logs -f server`.

## Photo uploads

The start screen takes a photo for an image search (drop, paste or "Upload a photo"; JPEG, PNG, WebP or GIF up to 8 MB; sign-in required). The browser posts it to the server, which stores it on disk (the `media` volume) under `uploads/<user id>/<random id>.<ext>`; the search runs on `storage://media/uploads/...`, which the server accepts only from that user. Search engines get a signed link that expires after an hour, and only the owner can request a link to view it. The photo is deleted with its investigation. Matches mean the same picture, never the same face.

## Where and when (photo location check)

An image investigation gets a "Where and when" section that helps check where and when a photo could have been taken, the way verification researchers do, with free public sources only:

- **Inputs:** the camera's own EXIF data (GPS rounded to about 1 km, capture time, camera), the claim you enter (a place you search for, type or pick on the map, and a date and time with its UTC offset; all optional, because the point is to check claims), and the Google Lens matches when reverse image search is set up.
- **Context:** where the sun stood and which way and how long shadows of upright things should fall (computed locally with the NOAA solar equations, shown on a sun dial), the weather that hour (Open-Meteo, no key), a district / city level place name (OpenStreetMap Nominatim, no key, at most one request a second), links to open the spot on OpenStreetMap, Google Maps, Street View and Mapillary, and optionally public webcams nearby (Windy Webcams API, free key `WINDY_WEBCAMS_KEY`) and the nearest public street-level images (Mapillary, free client token `MAPILLARY_TOKEN`). Without a key those two report themselves unavailable; everything else still works. Set the keys in the server's `.env`.
- **Checks:** plain-language checks, each with its own verdict (consistent, inconsistent, can't tell), the reason and what to look at in the photo, for example "Camera time is 12.2 hours from the claim" or "It was raining at the claimed time; check whether the photo shows wet ground". Change the claim at any time: only the location checks run again (`POST /cases/{id}/geo-check`).

Limits, on purpose: there is no overall "authenticity score". EXIF data is easy to strip or fake and camera clocks are often wrong; weather records are hourly and for a grid cell, not a street; Google Lens titles are vague. These checks support a person's judgement, they do not prove anything. It is about places and conditions: no face recognition, nothing about who is in the picture, no street addresses (coordinates stay rounded to about 1 km).

## Operator panel

`/admin` shows the person running a deployment what visitors search and where from: searches per day by outcome, a live feed (including refused searches), visitors with plain-English warning signs (bursts, many different targets, repeated limits, shared origins), and the controls to act: block or unblock a session, pause all searches, remove a case. Targets can be blurred with "Hide targets". Origins are stored as a keyed hash, never as an IP address; search records are deleted after 90 days. Refusals show with plain labels (too many at once, search still running, server busy, needed sign-in), and "Hit the burst limit" is a warning sign. "View case" opens any visitor's case read-only for abuse review (`/admin/cases/<id>`); every opening is recorded in that case's own history, which its owner sees.

Preview it with invented data at `/demo/admin` (works in every mode), or run the web app with `NEXT_PUBLIC_FIXTURES=1` and open `/admin`.

To use it for real:

1. Set `ADMIN_EMAILS` in the server's `.env` to your email (comma-separated for several) and restart the server.
2. Create the operator account on the server (it cannot be registered through the site): `docker compose exec server python -m gateway.manage create-user --email you@example.com --admin` (it asks for a password; add `--reset-password` to change it later; without Docker: `uv run python -m gateway.manage create-user ...`).
3. Sign in on the site with that email and password, then open the account menu: "Operator panel".

| Variable | Where | Purpose |
|---|---|---|
| `ADMIN_EMAILS` | server | Comma-separated operator emails (signed-in accounts). Empty: nobody can open `/admin`. |
| `JWT_SECRET` | server | Signs the sign-in tokens. Required. `SESSION_DAYS_USER` (30) and `SESSION_DAYS_ANON` (365) set token lifetimes. |
| `INTERNAL_SECRET` | server | Also the key of the origin hash. |
| `REQUIRE_SIGN_IN` | server | `true` (default): searching needs a signed-in account. `false` lets anonymous sessions search again (name search always needs an account). Mirror it in the web app with `NEXT_PUBLIC_REQUIRE_SIGN_IN`. |
| `SEARCHES_PER_SESSION_PER_10M`, `SEARCHES_PER_ORIGIN_PER_10M`, `SEARCHES_PER_ORIGIN_PER_DAY` | server | Burst and per-network limits (3, 5, 30). The operator is exempt. |
| `ACTIVE_SEARCHES_PER_SESSION`, `QUEUE_BACKLOG_MAX` | server | One unfinished search per session; refuse new searches while a queue holds more than 80 queued jobs (applies to the operator too). |
| `WORKER_CONCURRENCY`, `ENRICH_CONCURRENCY` | server | Jobs at once per queue (3, at most one heavy; three queues) and shared preview/avatar downloads (4). |

## Known limits

- One server on one machine: when many people search at once, later searches wait their turn. The scan panel then says "Waiting for other searches to finish · N ahead of you" with a rough estimate. Memory per queue is bounded by design (one heavy module at a time, shared download limit), but peak use on a small VPS was not measured; the compose file has a commented `mem_limit`.
- Live updates are one open connection per browser tab, and the server keeps no state outside Postgres and the media volume, so a restart only interrupts running jobs (they are retried). There is no high availability: one machine, one Postgres, backups are yours (see Deploy).
- Free sources rate-limit and occasionally block datacentre IPs; a blocked source shows as an error finding and the rest of the scan continues.
- Instagram, Facebook, TikTok and LinkedIn cannot be checked reliably by opening the profile page anonymously: Instagram, Facebook and Threads show every logged-out visitor the same page whether the account exists or not, TikTok's profile page is the same shell for every name, and LinkedIn answers many anonymous requests with a bot block (HTTP 999). Sherlock never uses logged-in accounts, fake accounts, paid proxies or third-party "viewer" sites. It asks the user-scanner library's own checks for these platforms, and when those give no clear answer (blocked, rate limited, private-looking) the platform is listed under "Couldn't check automatically" with a link to open the profile yourself. Sherlock says so instead of guessing; such a site is never counted as found or not found.
- The WhatsMyName dataset is no longer maintained (archived 2026-11-09) and its rules rot as sites change. `uv run python -m sherlock_core.data.rule_health` re-checks every rule against the site's own known accounts and a made-up name and writes `packages/core/sherlock_core/data/rule_health.json`; only rules marked `ok` run (369 of 690 on 2026-11-22, from a home connection; a datacentre run would disable more). Re-run it now and then and commit the file.
- From datacentre IPs many sites answer with walls or landing pages that look like "this account exists". When the profile preview already fetched such a page for a WhatsMyName or user-scanner hit, the hit is shown as "couldn't check" instead of found. Only the first 40 hits get a preview, so some false positives can remain.
- Existence checks say an account exists, not who owns it. Links come from profile data, so sparse profiles produce few correlations.
- The photo location check reads the photo again for each of its modules, and its Google Lens comparison waits at most 40 s for the Lens results of the same search; when they arrive later, check the claim again to compare them.
- Keyless web search for name lookups is best-effort. A SerpApi key (250 free searches a month) makes it reliable.

## Project layout

```
apps/web                 Next.js app
services/gateway         The server (API, auth, SSE, uploads, in-process queues)
packages/core            Shared library, SQL migrations and their tests
Dockerfile               Server image
docker-compose.yml       Postgres + server (+ optional Caddy)
scripts/dev_server.py    Local server with an embedded Postgres
docs/CONTRACTS.md        Interfaces between the parts
```

## Author

**Rao Ali Hassan** · [LinkedIn](https://www.linkedin.com/in/ali-hassan-36a43b318/) · [GitHub](https://github.com/MaximumCell)
