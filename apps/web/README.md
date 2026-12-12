# Sherlock web

The Next.js app for Sherlock v2. One search box on the start screen, then one guided page per
investigation: a three-step progress rail (Scanning → Check the links → Report ready) over
Summary, What we found, Possible links, People, Connections map, Next steps, History and Report.
Plain language by default; the **Advanced** switch (per browser) reveals data-source ids, queues,
attempts, finding keys, rule ids and raw JSON. `/demo` runs a short guided tour.

Pages are client-rendered data views behind a thin server shell:
the browser talks only to the Sherlock server (`NEXT_PUBLIC_API_URL`): sign-in, reads, live updates
(Server-Sent Events), uploads and commands all go through it. No page ever waits on the server during
render, so an unreachable server cannot break a page load.

## Environment

Copy `.env.example` to `.env.local`.

| Variable | Purpose |
|---|---|
| `NEXT_PUBLIC_API_URL` | Sherlock server base URL (default `http://localhost:8000`) |
| `NEXT_PUBLIC_REQUIRE_SIGN_IN` | Searches need a signed-in account (default on; mirror of the server's `REQUIRE_SIGN_IN`) |
| `NEXT_PUBLIC_FIXTURES` | `1` serves everything from the bundled fictional demo case |
| `NEXT_PUBLIC_FIXTURE_REQUIRE_SIGN_IN` | Fixture mode only: act like a deployment that requires sign-in |

Without `NEXT_PUBLIC_FIXTURES` the app always runs live against the server. Sign-in is email +
password; a guest session is created on first use and upgraded in place when an account is created
or signed into (its cases move over).
The session token lives in `localStorage` (`sherlock.session`).

## Scripts

| Script | What it does |
|---|---|
| `npm run dev` | Dev server |
| `npm run build` / `npm start` | Production build and server |
| `npm run lint` | ESLint (flat config, Next + TypeScript rules) |
| `npm run typecheck` | `tsc --noEmit` |
| `npm test` | Vitest + Testing Library |
| `npm run format` | Prettier |

## Fixture mode

```bash
NEXT_PUBLIC_FIXTURES=1 npm run dev
```

Every screen then works with no backend. To run a second dev server next to one that is already
running (Next allows one per build folder), give it its own folder:
`NEXT_DIST_DIR=.next-demo NEXT_PUBLIC_FIXTURES=1 npx next dev -p 3417`. The data layer has one interface, `DataSource`
(`lib/data/types.ts`), with two implementations: `lib/data/live.ts` (the server API; `lib/data/sse.ts` is its event-stream client) and
`lib/data/fixtures/` (in memory). The fixture source accepts every command, simulates job progress
with timers and emits the same change events as the live stream, so the UI code path is identical.
The `/demo` route always uses it, whatever the environment, and so does `/demo/admin`, the operator panel
on invented visitors and searches (`lib/admin/demo-source.ts`).

All fixture data is fictional: the handle `ada-fixture`, the name-search subject "Marlow Quince",
reserved `.example` domains, RFC 5737 addresses. Fixture mode also scores exposure locally
(`lib/data/fixtures/exposure.ts`) so the score reacts to scans and link decisions.

## Screenshots

| Start screen | Investigation |
|---|---|
| ![Start](docs/screenshots/home.png) | ![Investigation](docs/screenshots/overview.png) |
| **Connections map** | **Possible links** |
| ![Map](docs/screenshots/graph.png) | ![Links](docs/screenshots/review.png) |
| **People (name search)** | **Light theme** |
| ![People](docs/screenshots/people.png) | ![Light](docs/screenshots/home-light.png) |
| **What we found (profiles)** | **Mobile (375 px)** |
| ![Results](docs/screenshots/results.png) | ![Mobile](docs/screenshots/mobile.png) |
| **Scan in progress (demo replay)** | **Operator panel (demo data)** |
| ![Scanner](docs/screenshots/scanner.png) | ![Operator panel](docs/screenshots/admin.png) |

## Gateway calls

All from the browser with `Authorization: Bearer <session token>`, retried with backoff
while the server is unreachable (a "Waking the scan service…" notice appears after 3 s).
Reads (`GET /cases`, `/cases/{id}/findings|correlations|jobs|entities`, `/audit`), live updates
(`GET /events`), uploads (`POST /uploads`, `GET /uploads/url`) and auth (`/auth/*`) use the same server.

| Call | Used by |
|---|---|
| `GET /modules` | Data sources page, source names (falls back to the bundled catalogue) |
| `POST /cases`, `PATCH /cases/{id}`, `DELETE /cases/{id}` | Search box (with a source subset: create, then scan), header menu |
| `POST /cases/{id}/scan` (`hints` for `type: "name"`) | Add another target, search again, suggested next searches, retry a source |
| `POST /cases/{id}/jobs/{job}/cancel`, `POST /cases/{id}/wake` | Scan progress (stop), stuck-job wake (every 20 s at most) |
| `POST /cases/{id}/findings/{fid}/curate`, `POST /correlations/{id}/review` | Pin, Possible links |
| `GET /cases/{id}/report` | Report section (fetched when it scrolls into view) |
| `GET /cases/{id}/exposure` | Summary score and "What to do" |
| `GET /admin/*`, `POST /admin/*`, `DELETE /admin/cases/{id}` | Operator panel (`/admin`; `GET /admin/me` only for signed-in sessions, from the account menu without retries) |
| `GET /cases/{id}/candidates`, `POST /cases/{id}/candidates/{cid}/confirm` | People section (404 shows "not available yet") |

## Layout

```
app/                  routes (thin server shells) + error / not-found / loading
components/ui         shadcn/Radix primitives
components/shell      top bar, command palette, help and account menus, scan indicator, banners
components/search     the smart search box (type detection, acknowledgement, options)
components/start      start screen: hero search, examples, how it works, recent investigations
components/case       the investigation page: header, progress rail, section nav, and one folder
                      per section (scan, summary, found, links, people, map, next, history, report)
components/tour       first-run coach-mark tour of the demo
components/admin      operator panel (/admin, /demo/admin): gate, tiles, chart, feed, visitors, sheet
lib/admin             operator panel types, pure logic, gateway and demo (invented data) sources
lib/types.ts          mirrors packages/core/sherlock_core/models.py
lib/data              DataSource interface, live (server API) and fixture implementations, gateway client
lib/query             TanStack Query hooks, mutations and live-event cache patching
lib/graph             graph model + deterministic radial layout
lib/detect-target.ts  guesses the target type from free text (start screen chip)
lib/case-progress.ts  scan progress, the three rail steps, status lines; also case-summary,
                      finding-groups, remediation, sections (old ?tab= links map onto sections)
lib/platforms.ts      one platform identity (key, label, category) from GET /platforms, with a bundled
                      snapshot; lib/platform-glyphs.ts (simple-icons, lazy chunk), lib/profile.ts
                      (profile level, faces, provenance labels)
lib/finding-extras.ts parsers for module-specific finding shapes (DNS, services, wallet, image,
                      activity); unknown keys fall back to a generic key/value view
```
