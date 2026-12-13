"use client";

import { useQuery } from "@tanstack/react-query";
import { ExternalLink, ImageOff, Loader2, LocateFixed, LogIn, Play, Search, Webcam } from "lucide-react";
import { useMemo, useState, type FormEvent } from "react";
import { OsmMap, type MapMarker } from "@/components/case/geo/osm-map";
import { EmptyState, ErrorState, PageHeader } from "@/components/common/states";
import { useData } from "@/components/providers/data-provider";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import type { Point } from "@/lib/geo";
import {
  DEFAULT_RADIUS_KM,
  RADIUS_OPTIONS,
  isWindyPlayer,
  type NearbyQuery,
  type NearbyResult,
  type NearbyWebcam,
  type SectionStatus,
} from "@/lib/nearby";
import { useSession } from "@/lib/query/hooks";
import { requestSignIn } from "@/lib/sign-in-prompt";

const STALE_MS = 10 * 60 * 1000; // the server caches a lookup for 10 minutes too

const WEBCAM_MESSAGES: Record<Exclude<SectionStatus, "ok">, (radius: number) => string> = {
  none: (r) => `No public webcams are listed within ${r} km. Try a larger distance or another place.`,
  unavailable: () => "Webcams are not set up on this server yet, so none can be listed.",
  error: () => "The webcam service did not answer. Try again in a moment.",
};
const STREET_MESSAGES: Record<Exclude<SectionStatus, "ok">, string> = {
  none: "No street-level images were found close to this spot. Open the spot on a map below to look around.",
  unavailable: "Street-level images are not set up on this server yet, so none can be listed.",
  error: "The street-level image service did not answer. Try again in a moment.",
};

function Thumb({ src, className }: { src: string | null; className: string }) {
  if (!src) {
    return (
      <span
        className={`flex items-center justify-center bg-muted text-muted-foreground ${className}`}
        aria-hidden
      >
        <ImageOff className="h-5 w-5" />
      </span>
    );
  }
  return (
    // eslint-disable-next-line @next/next/no-img-element -- third-party thumbnail, not optimisable
    <img
      src={src}
      alt=""
      loading="lazy"
      referrerPolicy="no-referrer"
      className={`bg-muted object-cover ${className}`}
    />
  );
}

function WebcamCard({ cam, onWatch }: { cam: NearbyWebcam; onWatch: (cam: NearbyWebcam) => void }) {
  const where = [cam.city, cam.distanceKm !== null ? `${cam.distanceKm} km away` : null]
    .filter(Boolean)
    .join(" · ");
  return (
    <li className="panel flex flex-col overflow-hidden">
      <Thumb src={cam.thumbnail} className="aspect-video w-full" />
      <div className="flex flex-1 flex-col gap-3 p-3">
        <div className="min-w-0">
          <h3 className="truncate font-medium">{cam.title}</h3>
          {where ? <p className="text-sm text-muted-foreground">{where}</p> : null}
        </div>
        <div className="mt-auto">
          {isWindyPlayer(cam.player) ? (
            <Button size="sm" onClick={() => onWatch(cam)}>
              <Play aria-hidden />
              Watch
            </Button>
          ) : cam.url ? (
            <Button size="sm" variant="outline" asChild>
              <a href={cam.url} target="_blank" rel="noopener noreferrer nofollow">
                Open live view
                <ExternalLink aria-hidden />
              </a>
            </Button>
          ) : null}
        </div>
      </div>
    </li>
  );
}

function Results({
  result,
  radiusKm,
  onPick,
}: {
  result: NearbyResult;
  radiusKm: number;
  onPick: (p: Point) => void;
}) {
  const [watching, setWatching] = useState<NearbyWebcam | null>(null);
  const markers = useMemo<MapMarker[]>(() => {
    const out: MapMarker[] = [
      { key: "place", point: { lat: result.place.lat, lon: result.place.lon }, label: "Here", tone: "pick" },
    ];
    for (const c of result.webcams)
      if (c.point) out.push({ key: `cam-${c.id}`, point: c.point, label: c.title.slice(0, 24), tone: "camera" });
    for (const i of result.streetImages)
      if (i.point) out.push({ key: `img-${i.id}`, point: i.point, label: "Street image", tone: "claim" });
    return out;
  }, [result]);

  return (
    <div className="space-y-8">
      <div className="space-y-1">
        <p className="eyebrow">Showing</p>
        <h2 className="font-display text-2xl tracking-tight">{result.place.label}</h2>
        <p className="text-xs text-muted-foreground">
          The point is rounded to about 1 km. Within {radiusKm} km for webcams.
        </p>
      </div>

      <OsmMap
        markers={markers}
        label={`Map of ${result.place.label} with the webcams and street images found`}
        onPick={onPick}
        className="h-72 sm:h-96"
      />
      <p className="-mt-6 text-xs text-muted-foreground">Click the map to look around somewhere else.</p>

      <section aria-labelledby="cams-heading" className="space-y-3">
        <h2 id="cams-heading" className="flex items-center gap-2 text-lg font-semibold">
          <Webcam className="h-4 w-4 text-muted-foreground" aria-hidden />
          Public webcams
        </h2>
        {result.webcamsStatus === "ok" && result.webcams.length ? (
          <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3" aria-label="Public webcams nearby">
            {result.webcams.map((cam) => (
              <WebcamCard key={cam.id} cam={cam} onWatch={setWatching} />
            ))}
          </ul>
        ) : (
          <p className="text-sm text-muted-foreground" role="status">
            {WEBCAM_MESSAGES[result.webcamsStatus === "ok" ? "none" : result.webcamsStatus](radiusKm)}
          </p>
        )}
      </section>

      <section aria-labelledby="street-heading" className="space-y-3">
        <h2 id="street-heading" className="text-lg font-semibold">
          Street-level images
        </h2>
        {result.streetStatus === "ok" && result.streetImages.length ? (
          <ul className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6" aria-label="Street-level images nearby">
            {result.streetImages.map((img) => (
              <li key={img.id} className="space-y-1">
                <Thumb src={img.thumbnail} className="aspect-square w-full rounded-lg border border-border" />
                <p className="text-xs text-muted-foreground">
                  {[img.capturedOn, img.distanceKm !== null ? `${img.distanceKm} km away` : null]
                    .filter(Boolean)
                    .join(" · ") || "Mapillary"}
                </p>
                <a
                  href={img.url}
                  target="_blank"
                  rel="noopener noreferrer nofollow"
                  className="inline-flex items-center gap-1 text-sm underline underline-offset-2"
                >
                  Open in Mapillary
                  <ExternalLink className="h-3 w-3" aria-hidden />
                </a>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-sm text-muted-foreground" role="status">
            {STREET_MESSAGES[result.streetStatus === "ok" ? "none" : result.streetStatus]}
          </p>
        )}
      </section>

      {result.links.length ? (
        <section aria-labelledby="links-heading" className="space-y-3">
          <h2 id="links-heading" className="text-lg font-semibold">
            Look around yourself
          </h2>
          <ul className="flex flex-wrap gap-2">
            {result.links.map((l) => (
              <li key={l.key}>
                <a
                  href={l.url}
                  target="_blank"
                  rel="noopener noreferrer nofollow"
                  className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border px-2.5 text-sm transition-colors duration-1 hover:bg-muted"
                >
                  {l.label}
                  <ExternalLink className="h-3 w-3 text-muted-foreground" aria-hidden />
                </a>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      {result.attribution.length ? (
        <ul className="space-y-0.5 text-xs text-muted-foreground" aria-label="Sources">
          {result.attribution.map((a) => (
            <li key={a}>{a}</li>
          ))}
        </ul>
      ) : null}

      <Dialog open={watching !== null} onOpenChange={(open) => !open && setWatching(null)}>
        <DialogContent className="max-w-3xl">
          <DialogHeader>
            <DialogTitle>{watching?.title}</DialogTitle>
            <DialogDescription>
              {[watching?.city, "Player provided by windy.com"].filter(Boolean).join(" · ")}
            </DialogDescription>
          </DialogHeader>
          {watching && isWindyPlayer(watching.player) ? (
            <iframe
              src={watching.player}
              title={`${watching.title} player`}
              allow="fullscreen"
              allowFullScreen
              referrerPolicy="no-referrer"
              sandbox="allow-scripts allow-same-origin allow-popups allow-presentation"
              className="aspect-video w-full rounded-lg border border-border bg-muted"
            />
          ) : null}
          {watching?.url ? (
            <a
              href={watching.url}
              target="_blank"
              rel="noopener noreferrer nofollow"
              className="inline-flex items-center gap-1 text-sm underline underline-offset-2"
            >
              Open on windy.com
              <ExternalLink className="h-3 w-3" aria-hidden />
            </a>
          ) : null}
        </DialogContent>
      </Dialog>
    </div>
  );
}

export function CamerasView() {
  const { ds, mode } = useData();
  const session = useSession();
  const [text, setText] = useState("");
  const [radius, setRadius] = useState<number>(DEFAULT_RADIUS_KM);
  const [query, setQuery] = useState<NearbyQuery | null>(null);
  const [locating, setLocating] = useState(false);
  const [locateError, setLocateError] = useState<string | null>(null);

  const lookup = useQuery({
    queryKey: [mode, "nearby", query?.q ?? null, query?.lat ?? null, query?.lon ?? null, query?.radiusKm ?? null],
    queryFn: () => ds.nearby(query!),
    enabled: query !== null,
    staleTime: STALE_MS,
    retry: false,
  });

  const signedOut = session.data ? session.data.anonymous : !session.isPending;

  function submit(e: FormEvent) {
    e.preventDefault();
    const q = text.trim();
    if (!q) return;
    setLocateError(null);
    setQuery({ q, radiusKm: radius });
  }

  function pickPoint(p: Point) {
    setLocateError(null);
    setText("");
    setQuery({ lat: p.lat, lon: p.lon, radiusKm: radius });
  }

  function locateMe() {
    setLocateError(null);
    if (typeof navigator === "undefined" || !navigator.geolocation) {
      setLocateError("This browser cannot share its location. Type a place or pick one on the map.");
      return;
    }
    setLocating(true);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        setLocating(false);
        setText("");
        setQuery({ lat: pos.coords.latitude, lon: pos.coords.longitude, radiusKm: radius });
      },
      () => {
        setLocating(false);
        setLocateError("We could not get your location. Type a place or pick one on the map.");
      },
      { timeout: 10_000, maximumAge: 5 * 60 * 1000 },
    );
  }

  const header = (
    <PageHeader
      eyebrow="Look around"
      title="Live cameras"
      description="Public webcams and street-level images near a town, an area or a landmark. Nothing you look up is saved."
    />
  );

  if (session.isPending) {
    return (
      <div className="space-y-6">
        {header}
        <Skeleton className="h-40 w-full rounded-xl" />
      </div>
    );
  }

  if (signedOut) {
    return (
      <div className="space-y-6">
        {header}
        <EmptyState
          icon={Webcam}
          title="Sign in to look at live cameras"
          action={
            <Button onClick={() => requestSignIn("Sign in to look at live cameras.")}>
              <LogIn aria-hidden />
              Sign in
            </Button>
          }
        >
          Looking up cameras uses outside services, so it is kept to signed-in accounts.
        </EmptyState>
      </div>
    );
  }

  const shownRadius = query?.radiusKm ?? radius;
  return (
    <div className="space-y-6">
      {header}

      <form onSubmit={submit} className="panel grid gap-4 p-4 sm:grid-cols-[minmax(0,1fr)_9rem_auto] sm:items-end">
        <div className="space-y-1.5">
          <Label htmlFor="cameras-place">Place</Label>
          <div className="relative">
            <Search
              className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground"
              aria-hidden
            />
            <Input
              id="cameras-place"
              value={text}
              maxLength={120}
              placeholder="A town, an area or a landmark"
              autoComplete="off"
              className="pl-8"
              onChange={(e) => setText(e.target.value)}
            />
          </div>
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="cameras-radius">Distance for webcams</Label>
          <Select value={String(radius)} onValueChange={(v) => setRadius(Number(v))}>
            <SelectTrigger id="cameras-radius" aria-label="Distance for webcams">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {RADIUS_OPTIONS.map((r) => (
                <SelectItem key={r} value={String(r)}>
                  {r} km
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={!text.trim() || lookup.isFetching}>
            Look around
          </Button>
          <Button type="button" variant="outline" onClick={locateMe} disabled={locating}>
            {locating ? <Loader2 className="animate-spin" aria-hidden /> : <LocateFixed aria-hidden />}
            Use my location
          </Button>
        </div>
        <p className="text-xs text-muted-foreground sm:col-span-3">
          Your location is only used when you press the button. Or click the map to pick a spot.
        </p>
        {locateError ? (
          <p role="alert" className="text-sm text-warning sm:col-span-3">
            {locateError}
          </p>
        ) : null}
      </form>

      {query === null ? (
        <OsmMap
          markers={[]}
          label="Map: click to pick a spot to look around"
          onPick={pickPoint}
          className="h-72 sm:h-96"
        />
      ) : lookup.isPending ? (
        <div role="status" aria-label="Looking around" className="space-y-4">
          <p className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
            Looking for cameras nearby…
          </p>
          <Skeleton className="h-72 w-full rounded-lg sm:h-96" />
        </div>
      ) : lookup.isError ? (
        <ErrorState
          title="Could not look around"
          error={lookup.error}
          onRetry={() => void lookup.refetch()}
        />
      ) : (
        <Results result={lookup.data} radiusKm={shownRadius} onPick={pickPoint} />
      )}
    </div>
  );
}
