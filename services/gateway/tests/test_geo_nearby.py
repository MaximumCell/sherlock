"""GET /geo/nearby: sign-in, input, both lookups, per-section failures, cache, limits, no secrets."""
import json
from pathlib import Path

import httpx
import pytest
from gateway.routers import geo
from sherlock_core.geo import nearby

FIX = Path(__file__).parents[3] / "packages" / "core" / "tests" / "modules" / "fixtures"
SEARCH = f"{nearby.NOMINATIM}/search"
KEY, TOKEN = "windy-secret-key", "mapillary-secret-token"


def fx(name):
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


def auth(who):
    return {"Authorization": f"Bearer {who}"}


USER = auth("user")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(nearby, "NOMINATIM_MIN_INTERVAL_S", 0.0)
    monkeypatch.setenv("WINDY_WEBCAMS_KEY", KEY)
    monkeypatch.setenv("MAPILLARY_TOKEN", TOKEN)
    geo.reset_cache()
    yield
    geo.reset_cache()


@pytest.fixture
def up(respx_mock):
    """All three upstreams answering."""
    cam = fx("geo_windy_webcams")
    cam["webcams"][0]["player"] = {"day": "https://webcams.windy.com/webcams/public/embed/player/1/day"}
    return {
        "search": respx_mock.get(SEARCH).respond(json=fx("geo_nominatim_search")),
        "cams": respx_mock.get(nearby.WINDY_WEBCAMS).respond(json=cam),
        "street": respx_mock.get(nearby.MAPILLARY_IMAGES).respond(json=fx("geo_mapillary_images")),
    }


def test_place_text_gives_both_sections(client, up):
    r = client.get("/geo/nearby", params={"q": "Eiffel Tower"}, headers=USER)
    assert r.status_code == 200
    b = r.json()
    assert b["place"] == {"label": "Eiffel Tower, 7th Arrondissement, Paris, France", "lat": 48.86, "lon": 2.29}
    assert b["webcams_status"] == "ok" and len(b["webcams"]) == 1
    assert b["webcams"][0]["player"].startswith("https://webcams.windy.com/")
    assert b["street_status"] == "ok" and len(b["street_images"]) == 2
    assert set(b["links"]) == {"openstreetmap", "google_maps", "google_street_view", "mapillary"}
    assert b["attribution"] == ["Webcams provided by windy.com", "Street-level images from Mapillary"]
    assert up["cams"].calls[0].request.url.params["nearby"] == "48.86,2.29,15"
    text = r.text
    assert KEY not in text and TOKEN not in text


def test_lat_lon_skips_the_geocoder_and_uses_the_radius(client, up):
    r = client.get("/geo/nearby", params={"lat": 48.8584, "lon": 2.2945, "radius_km": 30}, headers=USER)
    assert r.status_code == 200 and not up["search"].called
    assert r.json()["place"] == {"label": "48.86, 2.29", "lat": 48.86, "lon": 2.29}
    assert up["cams"].calls[0].request.url.params["nearby"] == "48.86,2.29,30"


def test_bad_input_is_400(client, up):
    for params in ({}, {"q": "x", "lat": 1, "lon": 1}, {"lat": 1}, {"lat": 95, "lon": 0}, {"q": "   "}):
        assert client.get("/geo/nearby", params=params, headers=USER).status_code == 400
    assert client.get("/geo/nearby", params={"q": "x", "radius_km": 80}, headers=USER).status_code == 422
    assert client.get("/geo/nearby", params={"q": "x", "radius_km": 0}, headers=USER).status_code == 422


def test_needs_a_signed_in_account(client, up):
    assert client.get("/geo/nearby", params={"q": "Paris"}).status_code == 401
    assert client.get("/geo/nearby", params={"q": "Paris"}, headers=auth("nobody")).status_code == 401
    assert client.get("/geo/nearby", params={"q": "Paris"}, headers=auth("anon")).status_code == 401
    assert not up["search"].called


def test_unknown_place_is_404(client, respx_mock):
    respx_mock.get(SEARCH).respond(json=[])
    r = client.get("/geo/nearby", params={"q": "zzzzqqq"}, headers=USER)
    assert r.status_code == 404 and r.json()["detail"] == "We could not find that place."


def test_geocoder_down_is_502(client, respx_mock):
    respx_mock.get(SEARCH).respond(status_code=500)
    assert client.get("/geo/nearby", params={"q": "Paris"}, headers=USER).status_code == 502


def test_missing_keys_say_unavailable(client, up, monkeypatch):
    monkeypatch.delenv("WINDY_WEBCAMS_KEY")
    monkeypatch.delenv("MAPILLARY_TOKEN")
    b = client.get("/geo/nearby", params={"lat": 48.86, "lon": 2.29}, headers=USER).json()
    assert b["webcams_status"] == "unavailable" and b["street_status"] == "unavailable"
    assert b["webcams"] == [] and b["street_images"] == []
    assert not up["cams"].called and not up["street"].called


def test_nothing_nearby_says_none(client, respx_mock):
    respx_mock.get(nearby.WINDY_WEBCAMS).respond(json={"webcams": []})
    respx_mock.get(nearby.MAPILLARY_IMAGES).respond(json={"data": []})
    b = client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers=USER).json()
    assert b["webcams_status"] == "none" and b["street_status"] == "none"


def test_one_section_failing_leaves_the_other(client, respx_mock):
    respx_mock.get(nearby.WINDY_WEBCAMS).respond(status_code=500)
    respx_mock.get(nearby.MAPILLARY_IMAGES).respond(json=fx("geo_mapillary_images"))
    r = client.get("/geo/nearby", params={"lat": 48.86, "lon": 2.29}, headers=USER)
    assert r.status_code == 200
    b = r.json()
    assert b["webcams_status"] == "error" and b["street_status"] == "ok"
    assert KEY not in r.text and TOKEN not in r.text


def test_mapillary_timeouts_are_an_error_section(client, respx_mock):
    respx_mock.get(nearby.WINDY_WEBCAMS).respond(json=fx("geo_windy_webcams"))
    respx_mock.get(nearby.MAPILLARY_IMAGES).mock(side_effect=httpx.ReadTimeout("slow"))
    b = client.get("/geo/nearby", params={"lat": 48.86, "lon": 2.29}, headers=USER).json()
    assert b["street_status"] == "error" and b["webcams_status"] == "ok"


def test_cache_hit_on_the_rounded_point_and_radius(client, up):
    client.get("/geo/nearby", params={"lat": 48.8584, "lon": 2.2945}, headers=USER)
    client.get("/geo/nearby", params={"lat": 48.8601, "lon": 2.2901}, headers=USER)    # same 2-decimal point
    assert up["cams"].call_count == 1 and up["street"].call_count == 1
    client.get("/geo/nearby", params={"lat": 48.86, "lon": 2.29, "radius_km": 20}, headers=USER)
    assert up["cams"].call_count == 2


def test_failed_sections_are_not_cached(client, respx_mock):
    cams = respx_mock.get(nearby.WINDY_WEBCAMS).respond(status_code=500)
    respx_mock.get(nearby.MAPILLARY_IMAGES).respond(json={"data": []})
    for _ in range(2):
        client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers=USER)
    assert cams.call_count == 2


def test_rate_limit_per_user(client, up, monkeypatch):
    monkeypatch.setattr(geo, "PER_USER", (600, 3))
    codes = [client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers=USER).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers=USER)
    assert r.json()["detail"] and r.headers["retry-after"] == "600"
    assert client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers=auth("member")).status_code == 200


def test_rate_limit_per_origin(client, up, monkeypatch):
    monkeypatch.setattr(geo, "PER_ORIGIN", (600, 2))
    h = {"X-Forwarded-For": "203.0.113.9"}
    codes = [client.get("/geo/nearby", params={"lat": 1, "lon": 1}, headers={**who, **h}).status_code
             for who in (USER, auth("member"), auth("admin"))]
    assert codes == [200, 200, 429]
