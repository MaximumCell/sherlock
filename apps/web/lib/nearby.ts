/**
 * Live cameras: public webcams and street-level images near a place (`GET /geo/nearby`).
 * Nothing is stored; the server rounds every point to about 1 km. The server answers in snake_case,
 * the page works with these camelCase types.
 */
import type { Point } from "./geo";

export type SectionStatus = "ok" | "none" | "unavailable" | "error";

export interface NearbyWebcam {
  id: string;
  title: string;
  /** The webcam's page on windy.com. */
  url: string | null;
  thumbnail: string | null;
  city: string | null;
  distanceKm: number | null;
  /** An embeddable player page (live when the camera has a stream, else its timelapse). */
  player: string | null;
  point: Point | null;
}

export interface NearbyStreetImage {
  id: string;
  url: string;
  thumbnail: string | null;
  capturedOn: string | null;
  distanceKm: number | null;
  point: Point | null;
}

export interface NearbyResult {
  place: { label: string; lat: number; lon: number };
  webcams: NearbyWebcam[];
  webcamsStatus: SectionStatus;
  streetImages: NearbyStreetImage[];
  streetStatus: SectionStatus;
  links: { key: string; label: string; url: string }[];
  attribution: string[];
}

/** One lookup: a place name, or a point. */
export interface NearbyQuery {
  q?: string;
  lat?: number;
  lon?: number;
  radiusKm?: number;
}

export const RADIUS_OPTIONS = [5, 15, 30, 50] as const;
export const DEFAULT_RADIUS_KM = 15;

const LINK_LABELS: Record<string, string> = {
  openstreetmap: "OpenStreetMap",
  google_maps: "Google Maps",
  google_street_view: "Street View",
  mapillary: "Mapillary",
};

type Row = Record<string, unknown>;
const isRow = (v: unknown): v is Row => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v.trim() : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const httpsUrl = (v: unknown): string | null => {
  const s = str(v);
  return s && /^https:\/\//i.test(s) ? s : null;
};
const STATUSES: readonly string[] = ["ok", "none", "unavailable", "error"];
const status = (v: unknown): SectionStatus =>
  typeof v === "string" && STATUSES.includes(v) ? (v as SectionStatus) : "error";

function pointOf(r: Row): Point | null {
  const lat = num(r.latitude);
  const lon = num(r.longitude);
  return lat === null || lon === null ? null : { lat, lon };
}

/** Only Windy's own https pages may be framed. */
export function isWindyPlayer(url: string | null): url is string {
  if (!url) return false;
  try {
    const u = new URL(url);
    return u.protocol === "https:" && (u.hostname === "windy.com" || u.hostname.endsWith(".windy.com"));
  } catch {
    return false;
  }
}

export function toNearbyResult(body: unknown): NearbyResult {
  const r = isRow(body) ? body : {};
  const place = isRow(r.place) ? r.place : {};
  const lat = num(place.lat) ?? 0;
  const lon = num(place.lon) ?? 0;
  const webcams = (Array.isArray(r.webcams) ? r.webcams : []).flatMap((w): NearbyWebcam[] => {
    if (!isRow(w)) return [];
    const id = str(w.id);
    if (!id) return [];
    const player = httpsUrl(w.player);
    return [
      {
        id,
        title: str(w.title) ?? "Webcam",
        url: httpsUrl(w.url),
        thumbnail: httpsUrl(w.thumbnail),
        city: str(w.city),
        distanceKm: num(w.distance_km),
        player: isWindyPlayer(player) ? player : null,
        point: pointOf(w),
      },
    ];
  });
  const streetImages = (Array.isArray(r.street_images) ? r.street_images : []).flatMap(
    (i): NearbyStreetImage[] => {
      if (!isRow(i)) return [];
      const id = str(i.id);
      const url = httpsUrl(i.url);
      if (!id || !url) return [];
      return [
        {
          id,
          url,
          thumbnail: httpsUrl(i.thumbnail),
          capturedOn: str(i.captured_on),
          distanceKm: num(i.distance_km),
          point: pointOf(i),
        },
      ];
    },
  );
  const links = Object.entries(isRow(r.links) ? r.links : {}).flatMap(([key, v]) => {
    const url = httpsUrl(v);
    return url ? [{ key, label: LINK_LABELS[key] ?? key, url }] : [];
  });
  return {
    place: { label: str(place.label) ?? `${lat.toFixed(2)}, ${lon.toFixed(2)}`, lat, lon },
    webcams,
    webcamsStatus: status(r.webcams_status),
    streetImages,
    streetStatus: status(r.street_status),
    links,
    attribution: (Array.isArray(r.attribution) ? r.attribution : []).flatMap((a) => str(a) ?? []),
  };
}

/** The request path for a lookup. Coordinates go out rounded to two decimals (about 1 km). */
export function nearbyPath(query: NearbyQuery): string {
  const p = new URLSearchParams();
  if (query.q?.trim()) p.set("q", query.q.trim().slice(0, 200));
  else if (typeof query.lat === "number" && typeof query.lon === "number") {
    p.set("lat", String(Math.round(query.lat * 100) / 100));
    p.set("lon", String(Math.round(query.lon * 100) / 100));
  }
  if (query.radiusKm && query.radiusKm !== DEFAULT_RADIUS_KM) p.set("radius_km", String(query.radiusKm));
  return `/geo/nearby?${p.toString()}`;
}
