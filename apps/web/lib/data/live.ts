/**
 * Real data source: everything goes through our own server (`NEXT_PUBLIC_API_URL`).
 * Sessions are opaque bearer tokens kept in localStorage, reads are plain GET routes, live
 * updates are a Server-Sent Events stream and uploads are multipart POSTs.
 */
import { toast } from "sonner";
import type { AppEnv } from "../env";
import { toPlatformEntries } from "../platforms";
import type {
  BatchCancelled,
  Candidate,
  Case,
  Correlation,
  CreateCaseResult,
  Finding,
  Job,
  QueueStatus,
  ScanResult,
} from "../types";
import { createGatewayAdminSource } from "../admin/gateway-source";
import { searchPlacesOnline } from "../geo-search";
import { photoPath } from "../uploads";
import {
  createGateway,
  GatewayError,
  parseErrorDetail,
  type GatewayClient,
  type GatewayRequest,
} from "./gateway";
import {
  isRecord,
  toAuditEntry,
  toCandidate,
  toCase,
  toCorrelation,
  toEntity,
  toExposure,
  toFinding,
  toJob,
  toList,
  toModuleInfo,
  toQueueStatus,
} from "./mappers";
import { connectSse } from "./sse";
import type {
  CaseSummary,
  ChangeEvent,
  ChangeType,
  DataSource,
  JobDigest,
  RealtimeTable,
  SessionInfo,
} from "./types";

export const SESSION_STORAGE_KEY = "sherlock.session";
const LOGIN_TOKEN_PARAM = "login_token";

const ROW_MAPPERS = {
  cases: toCase,
  raw_findings: toFinding,
  correlations: toCorrelation,
  jobs: toJob,
  entities: toEntity,
} as const;

const CHANGE_TYPES: readonly string[] = ["INSERT", "UPDATE", "DELETE"];

/** One SSE `data:` payload -> a typed change; null for anything unusable. */
export function toChangeEvent(data: string): ChangeEvent | null {
  let payload: unknown;
  try {
    payload = JSON.parse(data);
  } catch {
    return null;
  }
  if (!isRecord(payload)) return null;
  const { table, type, id, row } = payload;
  if (typeof table !== "string" || !(table in ROW_MAPPERS)) return null;
  if (typeof type !== "string" || !CHANGE_TYPES.includes(type)) return null;
  const mapper = ROW_MAPPERS[table as RealtimeTable];
  if (type === "DELETE") {
    return typeof id === "string"
      ? ({ table, type: "DELETE", id, row: null } as ChangeEvent)
      : null;
  }
  if (!isRecord(row)) return null;
  const rowId = typeof id === "string" ? id : typeof row.id === "string" ? row.id : null;
  if (!rowId) return null;
  return { table, type: type as ChangeType, id: rowId, row: mapper(row) } as ChangeEvent;
}

function toSessionInfo(value: unknown): SessionInfo | null {
  if (!isRecord(value) || typeof value.id !== "string") return null;
  return {
    userId: value.id,
    anonymous: value.anonymous === true,
    email: typeof value.email === "string" ? value.email : null,
  };
}

function toTokenSession(value: unknown): { token: string; session: SessionInfo } | null {
  if (!isRecord(value) || typeof value.token !== "string" || !value.token) return null;
  const session = toSessionInfo(value.user);
  return session ? { token: value.token, session } : null;
}

function toDigest(value: unknown): JobDigest {
  const job = toJob(isRecord(value) ? value : {});
  return { status: job.status, progress: job.progress, batch_id: job.batch_id };
}

function toCaseSummary(value: unknown): CaseSummary {
  const r = isRecord(value) ? value : {};
  return {
    case: toCase(r.case),
    jobs: Array.isArray(r.jobs) ? r.jobs.map(toDigest) : [],
    pendingReviews: typeof r.pending_reviews === "number" ? r.pending_reviews : 0,
    foundCount: typeof r.found_count === "number" ? r.found_count : 0,
  };
}

export interface LiveDeps {
  fetchImpl?: typeof fetch;
  storage?: Pick<Storage, "getItem" | "setItem" | "removeItem"> | null;
}

function defaultStorage(): LiveDeps["storage"] {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null; // storage blocked: the session then lives in memory for this tab
  }
}

export function createLiveDataSource(env: AppEnv, deps: LiveDeps = {}): DataSource {
  const fetchImpl: typeof fetch = deps.fetchImpl ?? ((input, init) => fetch(input, init));
  const storage = deps.storage === undefined ? defaultStorage() : deps.storage;
  const gateway: GatewayClient = createGateway({ baseUrl: env.apiUrl, fetchImpl });

  let memoryToken: string | null = null;
  let current: SessionInfo | null = null;
  let pendingSession: Promise<SessionInfo | null> | null = null;
  let loginHandled = false;
  const listeners = new Set<(session: SessionInfo | null) => void>();

  const emit = (session: SessionInfo | null) => listeners.forEach((l) => l(session));

  function readToken(): string | null {
    try {
      return storage?.getItem(SESSION_STORAGE_KEY) || memoryToken;
    } catch {
      return memoryToken;
    }
  }
  function writeToken(token: string | null) {
    memoryToken = token;
    try {
      if (token) storage?.setItem(SESSION_STORAGE_KEY, token);
      else storage?.removeItem(SESSION_STORAGE_KEY);
    } catch {
      // blocked storage: memory only
    }
  }

  /** Tokens from another tab: reset and tell listeners, which re-read the session lazily. */
  if (typeof window !== "undefined") {
    window.addEventListener("storage", (event) => {
      if (event.key !== SESSION_STORAGE_KEY && event.key !== null) return;
      memoryToken = event.newValue;
      current = null;
      if (!event.newValue) {
        emit(null);
        return;
      }
      void getSession().then(emit, () => undefined);
    });
  }

  function storeSession(token: string, session: SessionInfo) {
    writeToken(token);
    current = session;
    emit(session);
  }

  async function startAnonymous(): Promise<SessionInfo | null> {
    const res = toTokenSession(await gateway<unknown>("/auth/anonymous", { method: "POST" }));
    if (!res) throw new Error("Could not start a session: unexpected answer from the server");
    storeSession(res.token, res.session);
    return res.session;
  }

  /** `?login_token=` from a magic link: exchange it, then take it out of the address bar. */
  async function verifyLoginToken(): Promise<void> {
    if (loginHandled || typeof window === "undefined") return;
    const url = new URL(window.location.href);
    const loginToken = url.searchParams.get(LOGIN_TOKEN_PARAM);
    if (!loginToken) return;
    loginHandled = true;
    url.searchParams.delete(LOGIN_TOKEN_PARAM);
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
    try {
      const res = toTokenSession(
        await gateway<unknown>("/auth/verify", {
          method: "POST",
          body: { login_token: loginToken },
          token: readToken(),
          retry: false,
        }),
      );
      if (res) storeSession(res.token, res.session);
    } catch (err) {
      // an expired or used link: carry on with the current (or a new guest) session, and say so
      toast.error("Could not sign you in", {
        description:
          err instanceof GatewayError && err.detail ? err.detail : "The sign-in link was not accepted. Request a new one.",
        duration: 10000,
      });
    }
  }

  async function ensureSession(): Promise<SessionInfo | null> {
    await verifyLoginToken();
    if (current && readToken()) return current;
    const token = readToken();
    if (token) {
      try {
        const me = toSessionInfo(await gateway<unknown>("/auth/me", { token }));
        if (me) {
          current = me;
          return me;
        }
      } catch (err) {
        if (!(err instanceof GatewayError) || err.status !== 401) throw err;
      }
      writeToken(null);
      current = null;
    }
    return startAnonymous();
  }

  function getSession(): Promise<SessionInfo | null> {
    pendingSession ??= ensureSession().finally(() => {
      pendingSession = null;
    });
    return pendingSession;
  }

  /** The server no longer knows `failed`: forget it and start a new guest session. */
  async function renewSession(failed: string | null) {
    if (failed === readToken()) {
      writeToken(null);
      current = null;
    }
    await getSession();
  }

  /** An authenticated request; a 401 starts a new anonymous session and tries once more. */
  async function command<T>(path: string, options: GatewayRequest = {}): Promise<T> {
    await getSession();
    const token = readToken();
    try {
      return await gateway<T>(path, { ...options, token });
    } catch (err) {
      if (!(err instanceof GatewayError) || err.status !== 401) throw err;
      await renewSession(token);
      return gateway<T>(path, { ...options, token: readToken() });
    }
  }

  const getList = async <T>(path: string, map: (row: unknown) => T): Promise<T[]> =>
    toList(await command<unknown>(path), map);

  function subscribe(path: string, onMessage: (data: string) => void, onOpen?: (reconnect: boolean) => void) {
    return connectSse({
      url: `${env.apiUrl}${path}`,
      fetchImpl,
      getToken: async () => {
        await getSession();
        return readToken();
      },
      onMessage,
      onOpen,
      onUnauthorized: () => renewSession(readToken()),
    });
  }

  async function uploadError(res: Response): Promise<GatewayError> {
    const text = await res.text().catch(() => "");
    return new GatewayError(res.status, parseErrorDetail(res.status, text));
  }

  return {
    mode: "live",
    searchNeedsAccount: env.requireSignIn,
    admin: createGatewayAdminSource(command),
    getSession,

    onSessionChange(cb) {
      listeners.add(cb);
      return () => {
        listeners.delete(cb);
      };
    },

    signInWithGitHub: () => Promise.reject(new Error("GitHub sign-in is not available. Use the email link.")),
    signInWithGoogle: () => Promise.reject(new Error("Google sign-in is not available. Use the email link.")),

    async signInWithEmail(email, redirectTo) {
      await command<unknown>("/auth/email", {
        method: "POST",
        body: { email, redirect_to: redirectTo },
        retry: false,
      });
      return "email_sent";
    },

    async signOut() {
      const token = readToken();
      if (token) {
        try {
          await gateway<void>("/auth/logout", { method: "POST", token, parse: "none", retry: false });
        } catch {
          // the token is dropped here either way; an unreachable server cannot keep it alive for us
        }
      }
      writeToken(null);
      current = null;
      emit(null);
    },

    async listCaseSummaries(): Promise<CaseSummary[]> {
      return getList("/cases", toCaseSummary);
    },
    async getCase(id) {
      try {
        return toCase(await command<unknown>(`/cases/${encodeURIComponent(id)}`));
      } catch (err) {
        if (err instanceof GatewayError && err.status === 404) return null;
        throw err;
      }
    },
    listFindings: (caseId) => getList(`/cases/${encodeURIComponent(caseId)}/findings`, toFinding),
    listCorrelations: (caseId) => getList(`/cases/${encodeURIComponent(caseId)}/correlations`, toCorrelation),
    listJobs: (caseId) => getList(`/cases/${encodeURIComponent(caseId)}/jobs`, toJob),
    listEntities: (caseId) => getList(`/cases/${encodeURIComponent(caseId)}/entities`, toEntity),
    listAudit: (caseId) =>
      getList(caseId ? `/audit?case_id=${encodeURIComponent(caseId)}` : "/audit", toAuditEntry),

    subscribeCase(caseId, onEvent, onResync) {
      return subscribe(
        `/events?case_id=${encodeURIComponent(caseId)}`,
        (data) => {
          const event = toChangeEvent(data);
          if (event) onEvent(event);
        },
        // refetch on every open: rows may have changed between the first load and the subscription,
        // or while the stream was down
        () => onResync?.(),
      );
    },

    subscribeCaseList(onChange) {
      return subscribe(
        "/events?scope=list",
        () => onChange(),
        // refetch on every open: changes may have been missed before or between connections
        () => onChange(),
      );
    },

    async listModules() {
      return toList(await gateway<unknown>("/modules"), toModuleInfo);
    },

    async listPlatforms() {
      // public and cacheable: no session, no retries (the bundled snapshot covers a sleeping server)
      return toPlatformEntries(await gateway<unknown>("/platforms", { retry: false }));
    },

    async createCase(body): Promise<CreateCaseResult> {
      const res = await command<unknown>("/cases", { method: "POST", body });
      const r = isRecord(res) ? res : {};
      return { case: toCase(r.case), jobs: toList(r.jobs, toJob) };
    },
    async updateCase(id, body): Promise<Case> {
      return toCase(await command<unknown>(`/cases/${id}`, { method: "PATCH", body }));
    },
    async deleteCase(id) {
      await command<void>(`/cases/${id}`, { method: "DELETE", parse: "none" });
    },
    async scan(caseId, body): Promise<ScanResult> {
      const res = await command<unknown>(`/cases/${caseId}/scan`, { method: "POST", body });
      const r = isRecord(res) ? res : {};
      return {
        batch_id: typeof r.batch_id === "string" ? r.batch_id : "",
        jobs: toList(r.jobs, toJob),
      };
    },
    async cancelJob(caseId, jobId): Promise<Job> {
      return toJob(
        await command<unknown>(`/cases/${caseId}/jobs/${jobId}/cancel`, { method: "POST" }),
      );
    },
    async cancelBatch(caseId, batchId): Promise<BatchCancelled> {
      const res = await command<unknown>(`/cases/${caseId}/batches/${batchId}/cancel`, {
        method: "POST",
      });
      const r = isRecord(res) ? res : {};
      return {
        batch_id: batchId,
        cancelled: typeof r.cancelled === "number" ? r.cancelled : 0,
        jobs: toList(r.jobs, toJob),
      };
    },
    async queueStatus(caseId): Promise<QueueStatus | null> {
      try {
        // polled: no cold-start retries (the next poll tries again)
        return toQueueStatus(
          await command<unknown>(`/queue/status?case_id=${encodeURIComponent(caseId)}`, { retry: false }),
        );
      } catch (err) {
        if (err instanceof GatewayError && (err.status === 404 || err.unreachable)) return null;
        throw err;
      }
    },
    async wake(caseId) {
      await command<void>(`/cases/${caseId}/wake`, { method: "POST", parse: "none", retry: false });
    },
    async curateFinding(caseId, findingId, curated): Promise<Finding> {
      return toFinding(
        await command<unknown>(`/cases/${caseId}/findings/${findingId}/curate`, {
          method: "POST",
          body: { curated },
        }),
      );
    },
    async reviewCorrelation(id, decision, note): Promise<Correlation> {
      return toCorrelation(
        await command<unknown>(`/correlations/${id}/review`, {
          method: "POST",
          body: note ? { decision, note } : { decision },
        }),
      );
    },
    async getReport(caseId) {
      return command<string>(`/cases/${caseId}/report`, { parse: "text" });
    },
    async getExposure(caseId) {
      return toExposure(await command<unknown>(`/cases/${caseId}/exposure`));
    },
    async listCandidates(caseId) {
      try {
        const res = await command<unknown>(`/cases/${caseId}/candidates`);
        const rows = Array.isArray(res) ? res : isRecord(res) ? res.candidates : [];
        return toList(rows, toCandidate)
          .filter((c): c is Candidate => c !== null)
          .sort((a, b) => b.score - a.score);
      } catch (err) {
        if (err instanceof GatewayError && (err.status === 404 || err.status === 405)) {
          // 404 for a missing case is handled by the case query itself
          return null;
        }
        throw err;
      }
    },
    async confirmCandidate(caseId, candidateId) {
      const res = await command<unknown>(
        `/cases/${caseId}/candidates/${encodeURIComponent(candidateId)}/confirm`,
        { method: "POST" },
      );
      const rows = Array.isArray(res) ? res : isRecord(res) ? res.entities : [];
      return toList(rows, toEntity);
    },

    async uploadPhoto(file, ext) {
      await getSession();
      const send = async (token: string | null) => {
        const form = new FormData();
        form.append("file", file, `photo.${ext}`); // a neutral name: the server ignores it anyway
        try {
          return await fetchImpl(`${env.apiUrl}/uploads`, {
            method: "POST",
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            body: form,
          });
        } catch {
          throw new GatewayError(0, "The server could not be reached.");
        }
      };
      let token = readToken();
      let res = await send(token);
      if (res.status === 401) {
        await renewSession(token);
        token = readToken();
        res = await send(token);
      }
      if (!res.ok) throw await uploadError(res);
      const body: unknown = await res.json().catch(() => null);
      if (!isRecord(body) || typeof body.value !== "string") {
        throw new GatewayError(res.status, "Unexpected answer from the upload.");
      }
      return body.value;
    },
    async geoCheck(caseId, body): Promise<ScanResult> {
      const res = await command<unknown>(`/cases/${caseId}/geo-check`, { method: "POST", body });
      const r = isRecord(res) ? res : {};
      return {
        batch_id: typeof r.batch_id === "string" ? r.batch_id : "",
        jobs: toList(r.jobs, toJob),
      };
    },
    searchPlaces: (query, signal) => searchPlacesOnline(query, signal),
    async photoUrl(value) {
      if (!photoPath(value)) return null;
      try {
        const res = await command<unknown>(`/uploads/url?value=${encodeURIComponent(value)}`, {
          retry: false,
        });
        return isRecord(res) && typeof res.url === "string" && res.url ? res.url : null;
      } catch {
        return null;
      }
    },
  };
}
