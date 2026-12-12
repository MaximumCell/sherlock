import { beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { resolveEnv } from "../env";
import { createLiveDataSource, SESSION_STORAGE_KEY, toChangeEvent } from "./live";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

const env = resolveEnv({ apiUrl: "http://api.test" });
const UID = "00000000-0000-4000-8000-0000000000aa";
const FILE = "0a0b0c0d-1e1f-4a2b-8c3d-4e5f6a7b8c9d";

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function memoryStorage(initial: Record<string, string> = {}) {
  const data = new Map(Object.entries(initial));
  return {
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
    removeItem: (k: string) => void data.delete(k),
  };
}

type Handler = (url: URL, init: RequestInit) => Response | Promise<Response>;
function mockFetch(routes: Record<string, Handler>) {
  const log: Array<{ method: string; path: string; auth: string | null; init: RequestInit }> = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = new URL(String(input));
    const method = init.method ?? "GET";
    const headers = new Headers(init.headers);
    log.push({ method, path: url.pathname + url.search, auth: headers.get("Authorization"), init });
    const handler = routes[`${method} ${url.pathname}`];
    if (!handler) return json(404, { detail: "Not Found" });
    return handler(url, init);
  });
  return { fn: fn as unknown as typeof fetch, log, mock: fn };
}

const anonUser = { id: UID, anonymous: true, email: null };

beforeEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("live session", () => {
  it("creates an anonymous session when there is none and stores the token", async () => {
    const storage = memoryStorage();
    const { fn, log } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "tok1", user: anonUser }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    const seen: unknown[] = [];
    ds.onSessionChange((s) => seen.push(s));
    // concurrent callers share one creation
    const [a, b] = await Promise.all([ds.getSession(), ds.getSession()]);
    expect(a).toEqual({ userId: UID, anonymous: true, email: null });
    expect(b).toEqual(a);
    expect(log.filter((l) => l.path === "/auth/anonymous")).toHaveLength(1);
    expect(storage.getItem(SESSION_STORAGE_KEY)).toBe("tok1");
    expect(seen).toEqual([a]);
  });

  it("reuses a stored token that /auth/me accepts", async () => {
    const storage = memoryStorage({ [SESSION_STORAGE_KEY]: "stored" });
    const { fn, log } = mockFetch({
      "GET /auth/me": () => json(200, { id: UID, anonymous: false, email: "a@b.co" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    expect(await ds.getSession()).toEqual({ userId: UID, anonymous: false, email: "a@b.co" });
    expect(log).toHaveLength(1);
    expect(log[0]?.auth).toBe("Bearer stored");
  });

  it("starts a new anonymous session when /auth/me says 401", async () => {
    const storage = memoryStorage({ [SESSION_STORAGE_KEY]: "stale" });
    const { fn } = mockFetch({
      "GET /auth/me": () => json(401, { detail: "Not signed in" }),
      "POST /auth/anonymous": () => json(201, { token: "fresh", user: anonUser }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    expect((await ds.getSession())?.userId).toBe(UID);
    expect(storage.getItem(SESSION_STORAGE_KEY)).toBe("fresh");
  });

  it("renews the session and retries once when a read answers 401", async () => {
    const storage = memoryStorage({ [SESSION_STORAGE_KEY]: "old" });
    let tokens = 0;
    const { fn, log } = mockFetch({
      "GET /auth/me": () => json(200, anonUser),
      "POST /auth/anonymous": () => json(201, { token: `new${++tokens}`, user: anonUser }),
      "GET /cases": (_u, init) =>
        new Headers(init.headers).get("Authorization") === "Bearer new1"
          ? json(200, [])
          : json(401, { detail: "expired" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    expect(await ds.listCaseSummaries()).toEqual([]);
    expect(storage.getItem(SESSION_STORAGE_KEY)).toBe("new1");
    expect(log.filter((l) => l.path === "/cases")).toHaveLength(2);
  });

  it("verifies a login_token from the URL, stores the new token and strips the parameter", async () => {
    window.history.replaceState(null, "", "/cases?x=1&login_token=magic#top");
    const storage = memoryStorage({ [SESSION_STORAGE_KEY]: "guest" });
    const { fn, log } = mockFetch({
      "POST /auth/verify": () => json(200, { token: "signed", user: { id: UID, anonymous: false, email: "me@x.co" } }),
      "GET /auth/me": () => json(200, { id: UID, anonymous: false, email: "me@x.co" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    const session = await ds.getSession();
    expect(session).toEqual({ userId: UID, anonymous: false, email: "me@x.co" });
    const verify = log.find((l) => l.path === "/auth/verify");
    expect(verify?.auth).toBe("Bearer guest");
    expect(JSON.parse(String(verify?.init.body))).toEqual({ login_token: "magic" });
    expect(storage.getItem(SESSION_STORAGE_KEY)).toBe("signed");
    expect(window.location.search).toBe("?x=1");
    expect(window.location.hash).toBe("#top");
  });

  it("tells the user when the sign-in link was rejected, and still strips it from the URL", async () => {
    window.history.replaceState(null, "", "/cases?login_token=old");
    vi.mocked(toast.error).mockClear();
    const detail = "This sign-in link has expired or was already used.";
    const { fn } = mockFetch({
      "POST /auth/verify": () => json(400, { detail }),
      "POST /auth/anonymous": () => json(201, { token: "guest", user: anonUser }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    expect((await ds.getSession())?.anonymous).toBe(true);
    expect(toast.error).toHaveBeenCalledTimes(1);
    expect(vi.mocked(toast.error).mock.calls[0]?.[1]).toMatchObject({ description: detail });
    expect(window.location.search).toBe("");
  });

  it("shows the gateway's own message when the server cannot be reached", async () => {
    window.history.replaceState(null, "", "/?login_token=old");
    vi.mocked(toast.error).mockClear();
    const fn = vi.fn(async (input: RequestInfo | URL) =>
      String(input).endsWith("/auth/verify")
        ? Promise.reject(new TypeError("offline"))
        : json(201, { token: "guest", user: anonUser }),
    );
    const ds = createLiveDataSource(env, { fetchImpl: fn as unknown as typeof fetch, storage: memoryStorage() });
    await ds.getSession();
    expect(toast.error).toHaveBeenCalledTimes(1);
    const description = (vi.mocked(toast.error).mock.calls[0]?.[1] as { description: string }).description;
    expect(description).toMatch(/did not respond/i);
  });

  it("calls onResync on every reconnect of a case stream, not on the first open", async () => {
    let opens = 0;
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/auth/anonymous")) return json(201, { token: "t", user: anonUser });
      opens += 1;
      return new Response(new ReadableStream({ start: (c) => c.close() }), {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      });
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn as unknown as typeof fetch, storage: memoryStorage() });
    const onResync = vi.fn();
    const stop = ds.subscribeCase("c1", () => undefined, onResync);
    await vi.waitFor(() => expect(opens).toBeGreaterThanOrEqual(2), { timeout: 4000 });
    stop();
    expect(onResync).toHaveBeenCalled();
    expect(onResync.mock.calls.length).toBe(opens - 1);
  });

  it("sends the email link request with redirect_to and reports email_sent", async () => {
    const { fn, log } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "POST /auth/email": () => json(202, { sent: true }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    expect(await ds.signInWithEmail("me@x.co", "http://localhost:3000/")).toBe("email_sent");
    const call = log.find((l) => l.path === "/auth/email");
    expect(call?.auth).toBe("Bearer t");
    expect(JSON.parse(String(call?.init.body))).toEqual({ email: "me@x.co", redirect_to: "http://localhost:3000/" });
  });

  it("rejects OAuth sign-in and signs out by clearing the token", async () => {
    const storage = memoryStorage();
    const { fn, log } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "POST /auth/logout": () => new Response(null, { status: 204 }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage });
    await expect(ds.signInWithGoogle("/")).rejects.toThrow(/not available/);
    await expect(ds.signInWithGitHub("/")).rejects.toThrow(/not available/);
    await ds.getSession();
    const seen: unknown[] = [];
    ds.onSessionChange((s) => seen.push(s));
    await ds.signOut();
    expect(log.some((l) => l.path === "/auth/logout" && l.auth === "Bearer t")).toBe(true);
    expect(storage.getItem(SESSION_STORAGE_KEY)).toBeNull();
    expect(seen).toEqual([null]);
  });
});

describe("live reads", () => {
  const caseRow = {
    id: "c1",
    owner_id: UID,
    title: "Ada",
    status: "open",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };

  it("maps case summaries from the snake_case API shape", async () => {
    const { fn } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "GET /cases": () =>
        json(200, [
          {
            case: caseRow,
            jobs: [{ status: "running", progress: 50, batch_id: "b1" }],
            pending_reviews: 3,
            found_count: 7,
          },
        ]),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    const [summary] = await ds.listCaseSummaries();
    expect(summary?.case.id).toBe("c1");
    expect(summary?.pendingReviews).toBe(3);
    expect(summary?.foundCount).toBe(7);
    expect(summary?.jobs).toEqual([{ status: "running", progress: 50, batch_id: "b1" }]);
  });

  it("returns null for a case the server says is not found", async () => {
    const { fn } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "GET /cases/nope": () => json(404, { detail: "case not found" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    expect(await ds.getCase("nope")).toBeNull();
  });
});

describe("live uploads", () => {
  it("posts the file as multipart and returns the storage value", async () => {
    const value = `storage://media/uploads/${UID}/${FILE}.png`;
    const { fn, log } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "POST /uploads": () => json(201, { value }),
      "GET /uploads/url": () => json(200, { url: "http://api.test/media/x?sig=1" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    expect(await ds.uploadPhoto(new Blob(["x"], { type: "image/png" }), "png")).toBe(value);
    const up = log.find((l) => l.path === "/uploads");
    expect(up?.auth).toBe("Bearer t");
    expect((up?.init.body as FormData).get("file")).toBeInstanceOf(Blob);
    expect(await ds.photoUrl(value)).toBe("http://api.test/media/x?sig=1");
    expect(log.at(-1)?.path).toBe(`/uploads/url?value=${encodeURIComponent(value)}`);
  });

  it("rejects with an error carrying the HTTP status, and photoUrl returns null on failure", async () => {
    const { fn } = mockFetch({
      "POST /auth/anonymous": () => json(201, { token: "t", user: anonUser }),
      "POST /uploads": () => json(413, { detail: "too large" }),
      "GET /uploads/url": () => json(404, { detail: "not found" }),
    });
    const ds = createLiveDataSource(env, { fetchImpl: fn, storage: memoryStorage() });
    await expect(ds.uploadPhoto(new Blob(["x"]), "png")).rejects.toMatchObject({ status: 413 });
    expect(await ds.photoUrl(`storage://media/uploads/${UID}/${FILE}.png`)).toBeNull();
    expect(await ds.photoUrl("https://example.com/x.png")).toBeNull();
  });
});

describe("toChangeEvent", () => {
  it("maps rows through the mappers and handles deletes", () => {
    const ev = toChangeEvent(
      JSON.stringify({ table: "jobs", type: "UPDATE", id: "j1", row: { id: "j1", case_id: "c1", status: "running" } }),
    );
    expect(ev).toMatchObject({ table: "jobs", type: "UPDATE", id: "j1", row: { id: "j1", status: "running" } });
    expect(toChangeEvent(JSON.stringify({ table: "jobs", type: "DELETE", id: "j1", row: null }))).toEqual({
      table: "jobs",
      type: "DELETE",
      id: "j1",
      row: null,
    });
    expect(toChangeEvent("not json")).toBeNull();
    expect(toChangeEvent(JSON.stringify({ table: "audit_log", type: "INSERT", id: "x", row: {} }))).toBeNull();
  });
});
