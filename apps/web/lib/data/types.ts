import type { AdminSource } from "../admin/types";
import type { PlaceHit } from "../geo";
import type { DataMode } from "../env";
import type { NearbyQuery, NearbyResult } from "../nearby";
import type { PlatformEntry } from "../platforms";
import type {
  AuditEntry,
  BatchCancelled,
  Candidate,
  Case,
  Correlation,
  CreateCaseBody,
  CreateCaseResult,
  Entity,
  Exposure,
  Finding,
  GeoCheckBody,
  Job,
  ModuleInfo,
  QueueStatus,
  ReviewDecision,
  ScanBody,
  ScanResult,
  UpdateCaseBody,
} from "../types";

export interface SessionInfo {
  userId: string;
  anonymous: boolean;
  email: string | null;
}

export type Unsubscribe = () => void;

export interface TableRows {
  cases: Case;
  raw_findings: Finding;
  correlations: Correlation;
  jobs: Job;
  entities: Entity;
}
export type RealtimeTable = keyof TableRows;
export type ChangeType = "INSERT" | "UPDATE" | "DELETE";

/** One Realtime change. `row` is null for DELETE. */
export type ChangeEvent = {
  [T in RealtimeTable]: { table: T; type: ChangeType; id: string; row: TableRows[T] | null };
}[RealtimeTable];

export type JobDigest = Pick<Job, "status" | "progress" | "batch_id">;

/** A case plus the few numbers the cases list needs. */
export interface CaseSummary {
  case: Case;
  jobs: JobDigest[];
  pendingReviews: number;
  foundCount: number;
}

/**
 * The single data-access interface of the web app.
 * `live.ts` implements it against our own server (reads, live updates, commands, uploads);
 * `fixtures/` implements it fully in memory.
 */
export interface DataSource {
  readonly mode: DataMode;
  /** Searches need a signed-in account here (the app asks for sign-in before calling the gateway). */
  readonly searchNeedsAccount: boolean;
  /** Operator panel (`/admin`): the gateway's `/admin/*` routes, or bundled fictional data. */
  readonly admin: AdminSource;

  // session
  getSession(): Promise<SessionInfo | null>;
  onSessionChange(cb: (session: SessionInfo | null) => void): Unsubscribe;
  /** Email + password sign-in; the current guest session (if any) hands its cases to the account. */
  signIn(email: string, password: string): Promise<SessionInfo>;
  /** Creates an account (the guest session becomes it) and signs in. */
  signUp(email: string, password: string): Promise<SessionInfo>;
  signOut(): Promise<void>;

  // reads (GET routes of the server, owner-scoped)
  listCaseSummaries(): Promise<CaseSummary[]>;
  getCase(id: string): Promise<Case | null>;
  listFindings(caseId: string): Promise<Finding[]>;
  listCorrelations(caseId: string): Promise<Correlation[]>;
  listJobs(caseId: string): Promise<Job[]>;
  listEntities(caseId: string): Promise<Entity[]>;
  listAudit(caseId?: string): Promise<AuditEntry[]>;

  // live updates (Server-Sent Events)
  /**
   * `onResync` fires each time the stream opens (first connect and every reconnect): rows may have
   * changed before the subscription was live or while it was down, so the caller should refetch.
   */
  subscribeCase(
    caseId: string,
    onEvent: (event: ChangeEvent) => void,
    onResync?: () => void,
  ): Unsubscribe;
  subscribeCaseList(onChange: () => void): Unsubscribe;

  // commands (gateway)
  listModules(): Promise<ModuleInfo[]>;
  /** `GET /platforms` (public): the platform registry behind labels and icons. */
  listPlatforms(): Promise<PlatformEntry[]>;
  createCase(body: CreateCaseBody): Promise<CreateCaseResult>;
  updateCase(id: string, body: UpdateCaseBody): Promise<Case>;
  deleteCase(id: string): Promise<void>;
  scan(caseId: string, body: ScanBody): Promise<ScanResult>;
  cancelJob(caseId: string, jobId: string): Promise<Job>;
  /** Stop one search: every queued or running job of the batch. */
  cancelBatch(caseId: string, batchId: string): Promise<BatchCancelled>;
  /** Queue position of the case's search; null when unknown (gateway asleep or too old). */
  queueStatus(caseId: string): Promise<QueueStatus | null>;
  wake(caseId: string): Promise<void>;
  curateFinding(caseId: string, findingId: string, curated: boolean): Promise<Finding>;
  reviewCorrelation(id: string, decision: ReviewDecision, note?: string): Promise<Correlation>;
  getReport(caseId: string): Promise<string>;
  getExposure(caseId: string): Promise<Exposure>;
  /** Ranked people for a name search; `null` when the gateway does not offer it yet (404). */
  listCandidates(caseId: string): Promise<Candidate[] | null>;
  /** Records the choice; returns the entities added as pivot suggestions (no scans start). */
  confirmCandidate(caseId: string, candidateId: string): Promise<Entity[]>;

  // photo uploads (private `media` storage on the server, see lib/uploads.ts)
  /** Uploads a checked photo to `media/uploads/<uid>/<random uuid>.<ext>`; returns the
   *  `storage://` target value. Rejects with the upload error (see `classifyUploadError`). */
  uploadPhoto(file: Blob, ext: string): Promise<string>;
  /** A short-lived URL to show an uploaded photo to its owner; null when it cannot be shown. */
  photoUrl(value: string): Promise<string | null>;

  // photo location check ("Where and when")
  /** `POST /cases/{id}/geo-check`: set or clear the claim and re-run `geo_context` only. */
  geoCheck(caseId: string, body: GeoCheckBody): Promise<ScanResult>;
  /** Town and area names for the claim form (free public geocoder, called from the browser). */
  searchPlaces(query: string, signal?: AbortSignal): Promise<PlaceHit[]>;

  // live cameras (public webcams and street-level images near a place; nothing is stored)
  /** `GET /geo/nearby`: signed-in accounts only (401 otherwise); 404 when the place is not found. */
  nearby(query: NearbyQuery): Promise<NearbyResult>;
}
