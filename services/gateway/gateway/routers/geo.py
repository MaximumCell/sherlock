"""Live cameras: public webcams and street-level images near a place. A lookup, nothing is stored.

`GET /geo/nearby?q=<place>` or `?lat=&lon=`: signed-in accounts only (anonymous sessions and missing
tokens get 401). The Windy key and the Mapillary token live on the server and never appear in a
response, a log line or an error; an upstream that fails only turns its own section into "error".
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sherlock_core.geo import nearby
from sherlock_core.modules._util import UpstreamError
from sherlock_core.modules.base import new_http_client
from sherlock_core.store import Store, get_store

from gateway.auth import CurrentPrincipal
from gateway.visitors import Origin, get_origin

log = logging.getLogger("sherlock.gateway.geo")
router = APIRouter(prefix="/geo", tags=["geo"])

PER_USER = (600, 30)             # (window seconds, lookups)
PER_ORIGIN = (600, 60)
CACHE_TTL_S = 600.0
CACHE_MAX = 500
SIGN_IN = "Sign in with an account to look at live cameras."
NOT_FOUND = "We could not find that place."
GEOCODER_DOWN = "The place search is not answering right now. Try again in a moment."
ATTRIBUTION = ["Webcams provided by windy.com", "Street-level images from Mapillary"]

StoreDep = Annotated[Store, Depends(get_store)]
OriginDep = Annotated[Origin, Depends(get_origin)]

# (rounded lat, rounded lon, radius) -> (expires at, monotonic clock; the two sections)
_cache: dict[tuple[float, float, float], tuple[float, dict[str, Any]]] = {}


def reset_cache() -> None:
    _cache.clear()


def _limit(store: Store, key: str, rule: tuple[int, int], message: str) -> None:
    window, limit = rule
    if not store.hit_rate_limit(key, window, limit):
        raise HTTPException(429, message, headers={"Retry-After": str(window)})


async def _webcams(http: httpx.AsyncClient, lat: float, lon: float, radius_km: float) -> dict[str, Any]:
    if not nearby.webcams_configured():
        return {"webcams": [], "webcams_status": "unavailable"}
    try:
        rows = await nearby.fetch_webcams(http, lat, lon, radius_km)
    except (nearby.NearbyError, RuntimeError) as e:          # reasons carry no key or URL
        log.warning("webcam lookup failed: %s", type(e).__name__)
        return {"webcams": [], "webcams_status": "error"}
    return {"webcams": rows, "webcams_status": "ok" if rows else "none"}


async def _street(http: httpx.AsyncClient, lat: float, lon: float) -> dict[str, Any]:
    if not nearby.street_images_configured():
        return {"street_images": [], "street_status": "unavailable"}
    try:
        rows, _ = await nearby.fetch_street_images(http, lat, lon)
    except (nearby.NearbyError, RuntimeError) as e:
        log.warning("street image lookup failed: %s", type(e).__name__)
        return {"street_images": [], "street_status": "error"}
    return {"street_images": rows, "street_status": "ok" if rows else "none"}


async def _sections(lat: float, lon: float, radius_km: float) -> dict[str, Any]:
    key = (lat, lon, round(radius_km, 1))
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    async with new_http_client() as http:
        cams, street = await asyncio.gather(_webcams(http, lat, lon, radius_km), _street(http, lat, lon))
    sections = {**cams, **street}
    if "error" not in (sections["webcams_status"], sections["street_status"]):   # retry failures sooner
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[key] = (now + CACHE_TTL_S, sections)
    return sections


@router.get("/nearby")
async def nearby_lookup(
    principal: CurrentPrincipal, store: StoreDep, origin: OriginDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    lat: Annotated[float | None, Query()] = None,
    lon: Annotated[float | None, Query()] = None,
    radius_km: Annotated[float, Query(ge=1, le=50)] = float(nearby.WEBCAM_RADIUS_KM),
):
    if principal.is_anonymous:
        raise HTTPException(401, SIGN_IN, headers={"WWW-Authenticate": "Bearer"})
    text = (q or "").strip()
    by_point = lat is not None or lon is not None
    if bool(text) == by_point:
        raise HTTPException(400, "Give a place name (q) or a point (lat and lon), not both and not neither.")
    if by_point and (lat is None or lon is None or not -90 <= lat <= 90 or not -180 <= lon <= 180):
        raise HTTPException(400, "Give both lat (-90 to 90) and lon (-180 to 180).")

    await asyncio.to_thread(_limit, store, f"geo:user:{principal.user_id}", PER_USER,
                            "You have looked up a lot of places. Try again in a few minutes.")
    if origin.ip_hash:
        await asyncio.to_thread(_limit, store, f"geo:origin:{origin.ip_hash}", PER_ORIGIN,
                                "Too many lookups from this network. Try again in a few minutes.")

    if text:
        try:
            async with new_http_client() as http:
                hit = await nearby.geocode(http, text)
        except (httpx.HTTPError, UpstreamError) as e:
            log.warning("place search failed: %s", type(e).__name__)
            raise HTTPException(502, GEOCODER_DOWN) from None
        if hit.get("lat") is None:
            raise HTTPException(404, NOT_FOUND)
        point = (hit["lat"], hit["lon"])
        label = hit.get("label") or text
    else:
        point = (nearby.round_point(lat), nearby._r(lon))      # type: ignore[arg-type]
        label = f"{point[0]}, {point[1]}"

    sections = await _sections(point[0], point[1], radius_km)
    return {
        "place": {"label": label, "lat": point[0], "lon": point[1]},
        **sections,
        "links": nearby.links_for(*point),
        "attribution": ATTRIBUTION,
    }
