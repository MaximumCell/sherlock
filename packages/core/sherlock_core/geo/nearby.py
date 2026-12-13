"""Public webcams and street-level images near a place: plain async lookups, shared by the
`geo_webcams` / `geo_street_images` modules and the gateway's `GET /geo/nearby` route.

  geocode(http, text)                        a place name -> a coarse, rounded point (Nominatim)
  fetch_webcams(http, lat, lon, radius_km)   public webcams near a point (Windy Webcams API, key)
  fetch_street_images(http, lat, lon)        nearest public Mapillary images (token)

Nominatim's usage policy (at most one request per second, a real User-Agent) is kept by one lock and
one clock for the whole process. The Windy key and the Mapillary token are read from the environment
here, sent only as a header / query parameter, and never appear in a returned value or an error:
failures raise `NearbyError` with a short, key-free reason.
"""
from __future__ import annotations

import asyncio
import math
import os
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from sherlock_core.geo import claims as geo_claims
from sherlock_core.modules._util import UpstreamError, clean, describe_http_error
from sherlock_core.modules.base import DEFAULT_UA

NOMINATIM = "https://nominatim.openstreetmap.org"
WINDY_WEBCAMS = "https://api.windy.com/webcams/api/v3/webcams"
MAPILLARY_IMAGES = "https://graph.mapillary.com/images"
NOMINATIM_MIN_INTERVAL_S = 1.1  # usage policy: at most one request per second
WEBCAM_RADIUS_KM = 15
STREET_RADII_M = (300, 1000)    # Mapillary search: a small box first, widened once if empty
MAPILLARY_TIMEOUT_S = 25.0
MAX_WEBCAMS = 6
MAX_STREET_IMAGES = 6
MAPILLARY_LIMIT = 10
_DISTRICT_KEYS = ("city_district", "suburb", "borough", "district")
_CITY_KEYS = ("city", "town", "village", "municipality")
_LANDMARK_CATEGORIES = frozenset({"tourism", "historic", "man_made", "natural", "leisure"})
_PLAYER_ORDER = ("live", "day", "month", "year", "lifetime")

_nominatim_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
_nominatim_last = 0.0


class NearbyError(Exception):
    """An upstream could not answer; the message is safe to store and show (no key, token or URL)."""


class MapillaryDown(NearbyError):
    """Mapillary could not answer; the message is safe to store (no token, no URL)."""


def _r(v: float) -> float:
    return geo_claims.round_coord(v)


def round_point(v: float) -> float:
    """A coordinate rounded to about 1 km."""
    return _r(v)


def _json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return None


def _obj(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


# ----------------------------------------------------------------------------- places
def links_for(lat: float, lon: float) -> dict[str, str]:
    """Ready-made links to open a (rounded) point on public maps and street-level imagery."""
    lat, lon = _r(lat), _r(lon)
    return {
        "openstreetmap": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}",
        "google_maps": f"https://www.google.com/maps/search/?api=1&query={lat},{lon}",
        "google_street_view": f"https://www.google.com/maps/@?api=1&map_action=pano&viewpoint={lat},{lon}",
        "mapillary": f"https://www.mapillary.com/app/?lat={lat}&lng={lon}&z=16",
    }


def coarse_address(address: Any) -> dict[str, str]:
    """District / city / state / country only. Never a street, house number or postcode."""
    if not isinstance(address, dict):
        return {}
    city = next((str(address[k]) for k in _CITY_KEYS if address.get(k)), None)
    district = next((str(address[k]) for k in _DISTRICT_KEYS if address.get(k) and address.get(k) != city), None)
    out = {
        "district": district, "city": city, "state": address.get("state"),
        "country": address.get("country"),
        "country_code": str(address.get("country_code") or "").upper() or None,
    }
    return {k: str(v)[:80] for k, v in out.items() if v}


def place_label(place: dict[str, Any]) -> str | None:
    parts = [place.get("landmark"), place.get("district"), place.get("city"), place.get("country")]
    seen: list[str] = []
    for p in parts:
        if p and p not in seen:
            seen.append(p)
    return ", ".join(seen) or None


async def nominatim(http: httpx.AsyncClient, path: str, params: dict[str, Any]) -> Any:
    """One Nominatim request: one at a time per process, at most one per second."""
    global _nominatim_last
    loop = asyncio.get_running_loop()
    lock = _nominatim_locks.get(loop)
    if lock is None:
        _nominatim_locks.clear()
        lock = _nominatim_locks[loop] = asyncio.Lock()
    async with lock:
        wait = NOMINATIM_MIN_INTERVAL_S - (time.monotonic() - _nominatim_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            r = await http.get(f"{NOMINATIM}/{path}", params={**params, "format": "jsonv2",
                                                              "accept-language": "en"},
                               headers={"User-Agent": DEFAULT_UA}, timeout=12.0)
        finally:
            _nominatim_last = time.monotonic()
    if r.status_code != 200:
        raise UpstreamError(describe_http_error(r))
    return _json(r)


async def geocode(http: httpx.AsyncClient, text: str) -> dict[str, Any]:
    """The best match for a place name: {lat, lon, label, precise, landmark?, district?, city?, ...},
    coordinates rounded to about 1 km; {} when nothing matches. Raises httpx.HTTPError / UpstreamError
    when Nominatim cannot be reached."""
    body = await nominatim(http, "search", {"q": text, "limit": 1, "addressdetails": 1})
    if not isinstance(body, list) or not body or not isinstance(body[0], dict):
        return {}
    hit = body[0]
    try:
        lat, lon = _r(float(hit["lat"])), _r(float(hit["lon"]))
    except (KeyError, TypeError, ValueError):
        return {}
    out: dict[str, Any] = {"lat": lat, "lon": lon, **coarse_address(hit.get("address"))}
    if hit.get("category") in _LANDMARK_CATEGORIES and hit.get("name"):
        out["landmark"] = str(hit["name"])[:80]
    rank = hit.get("place_rank")
    out["precise"] = isinstance(rank, int) and rank >= 25
    out["label"] = place_label(out) or text
    return out


# ----------------------------------------------------------------------------- webcams (Windy)
def _player_url(player: Any) -> str | None:
    """The embeddable player page. Windy v3 returns `player: {live?, day, month, year, lifetime}`, each
    an https iframe URL on windy.com (`live` only for cameras with a live stream; the free plan's players
    are the timelapse ones and show ads). Prefer live, then day; anything off windy.com is dropped."""
    for key in _PLAYER_ORDER:
        v = _obj(player).get(key)
        v = v.get("embed") if isinstance(v, dict) else v        # tolerate the older {embed} shape
        if isinstance(v, str):
            parts = urlsplit(v)
            host = (parts.hostname or "").lower()
            if parts.scheme == "https" and (host == "windy.com" or host.endswith(".windy.com")):
                return v
    return None


def webcam_rows(body: dict[str, Any], lat: float, lon: float) -> list[dict[str, Any]]:
    cams = []
    for w in body.get("webcams") or []:
        if not isinstance(w, dict) or w.get("status", "active") != "active":
            continue
        loc, urls = _obj(w.get("location")), _obj(w.get("urls"))
        current = _obj(_obj(w.get("images")).get("current"))
        wid = w.get("webcamId") or w.get("id")
        km = None
        if isinstance(loc.get("latitude"), int | float) and isinstance(loc.get("longitude"), int | float):
            km = round(geo_claims.haversine_km(lat, lon, loc["latitude"], loc["longitude"]), 1)
        cams.append(clean({
            "id": str(wid) if wid else None, "title": str(w.get("title") or "Webcam")[:120],
            "url": urls.get("detail") or (f"https://www.windy.com/webcams/{wid}" if wid else None),
            "thumbnail": current.get("thumbnail") or current.get("preview"),
            "city": loc.get("city"), "distance_km": km, "provider": "Windy Webcams",
            "player": _player_url(w.get("player")),
            "latitude": loc.get("latitude") if isinstance(loc.get("latitude"), int | float) else None,
            "longitude": loc.get("longitude") if isinstance(loc.get("longitude"), int | float) else None,
        }))
    cams.sort(key=lambda c: c.get("distance_km", 1e9))
    return cams


def webcams_configured() -> bool:
    return bool(os.getenv("WINDY_WEBCAMS_KEY", "").strip())


def street_images_configured() -> bool:
    return bool(os.getenv("MAPILLARY_TOKEN", "").strip())


async def fetch_webcams(http: httpx.AsyncClient, lat: float, lon: float,
                        radius_km: float = WEBCAM_RADIUS_KM) -> list[dict[str, Any]]:
    """Public webcams within `radius_km` of the point, nearest first (at most MAX_WEBCAMS). Raises
    RuntimeError when WINDY_WEBCAMS_KEY is not set and NearbyError (key-free reason) on a failure."""
    key = os.getenv("WINDY_WEBCAMS_KEY", "").strip()
    if not key:
        raise RuntimeError("WINDY_WEBCAMS_KEY is not set")
    try:
        r = await http.get(WINDY_WEBCAMS, params={
            "nearby": f"{lat},{lon},{radius_km:g}", "limit": MAX_WEBCAMS,
            "include": "images,urls,location,player",
        }, headers={"x-windy-api-key": key, "User-Agent": DEFAULT_UA}, timeout=12.0)
    except httpx.HTTPError as e:   # never echo the request (the key is a header, but stay terse)
        raise NearbyError(type(e).__name__) from None
    body = _json(r)
    if r.status_code != 200 or not isinstance(body, dict):
        raise NearbyError(describe_http_error(r))
    return webcam_rows(body, lat, lon)


# ----------------------------------------------------------------------------- street images (Mapillary)
def mapillary_images(body: dict[str, Any], lat: float, lon: float) -> list[dict[str, Any]]:
    out = []
    for img in body.get("data") or []:
        if not isinstance(img, dict) or not img.get("id"):
            continue
        geom = img.get("computed_geometry") if isinstance(img.get("computed_geometry"), dict) else {}
        coords = geom.get("coordinates") if isinstance(geom.get("coordinates"), list) else None
        km = here = None
        if coords and len(coords) == 2 and all(isinstance(c, int | float) for c in coords):
            km = round(geo_claims.haversine_km(lat, lon, coords[1], coords[0]), 2)
            here = (coords[1], coords[0])
        captured = img.get("captured_at")
        when = (datetime.fromtimestamp(captured / 1000, UTC).date().isoformat()
                if isinstance(captured, int | float) else None)
        out.append(clean({
            "id": str(img["id"]), "thumbnail": img.get("thumb_256_url"), "captured_on": when,
            "url": f"https://www.mapillary.com/app/?pKey={img['id']}", "distance_km": km,
            "latitude": here[0] if here else None, "longitude": here[1] if here else None,
        }))
    out.sort(key=lambda i: i.get("distance_km", 1e9))
    return out[:MAX_STREET_IMAGES]


async def mapillary_search(http: httpx.AsyncClient, token: str, lat: float, lon: float, radius_m: int
                           ) -> dict[str, Any]:
    """One Mapillary images search in a box of about `radius_m` around the point, retried once on a
    timeout. Raises MapillaryDown with a token-free reason when it cannot answer."""
    dlat = radius_m / 111_320.0
    dlon = dlat / max(0.01, math.cos(math.radians(lat)))
    params = {
        "access_token": token, "fields": "id,thumb_256_url,captured_at,computed_geometry",
        "bbox": ",".join(f"{round(v, 4):g}" for v in (lon - dlon, lat - dlat, lon + dlon, lat + dlat)),
        "limit": MAPILLARY_LIMIT,
    }
    for attempt in (1, 2):
        try:
            r = await http.get(MAPILLARY_IMAGES, params=params, timeout=MAPILLARY_TIMEOUT_S)
            break
        except httpx.TimeoutException as e:    # never echo the request URL: it carries the token
            if attempt == 2:
                raise MapillaryDown(f"{type(e).__name__}, tried twice") from None
        except httpx.HTTPError as e:
            raise MapillaryDown(type(e).__name__) from None
    body = _json(r)
    if r.status_code != 200 or not isinstance(body, dict):
        raise MapillaryDown(describe_http_error(r))
    return body


async def fetch_street_images(http: httpx.AsyncClient, lat: float, lon: float
                              ) -> tuple[list[dict[str, Any]], int]:
    """The nearest public Mapillary images: a small box first, widened once when empty. Returns
    (images, radius searched in metres). Raises RuntimeError when MAPILLARY_TOKEN is not set and
    MapillaryDown (token-free reason) when Mapillary cannot answer."""
    token = os.getenv("MAPILLARY_TOKEN", "").strip()
    if not token:
        raise RuntimeError("MAPILLARY_TOKEN is not set")
    images: list[dict[str, Any]] = []
    searched = STREET_RADII_M[0]
    started = time.monotonic()
    for radius in STREET_RADII_M:
        if radius != STREET_RADII_M[0] and time.monotonic() - started > 2 * MAPILLARY_TIMEOUT_S:
            break                            # stay inside the caller's time cap
        body = await mapillary_search(http, token, lat, lon, radius)
        images, searched = mapillary_images(body, lat, lon), radius
        if images:
            break
    return images, searched
