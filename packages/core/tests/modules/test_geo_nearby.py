"""geo.nearby: the shared lookups behind the geo modules and the live cameras route (offline)."""
import httpx
import pytest
from sherlock_core.geo import nearby

CAM = {
    "webcamId": 7, "title": "Harbour", "status": "active",
    "location": {"city": "Oslo", "latitude": 59.91, "longitude": 10.75},
    "images": {"current": {"thumbnail": "https://images-webcams.windy.com/t.jpg"}},
    "urls": {"detail": "https://www.windy.com/webcams/7"},
}


def test_player_prefers_live_then_day_and_only_windy_https():
    live = {"live": "https://webcams.windy.com/webcams/public/embed/player/7/live",
            "day": "https://webcams.windy.com/webcams/public/embed/player/7/day"}
    assert nearby.webcam_rows({"webcams": [{**CAM, "player": live}]}, 59.9, 10.7)[0]["player"].endswith("/live")
    day = {"day": live["day"]}
    assert nearby.webcam_rows({"webcams": [{**CAM, "player": day}]}, 59.9, 10.7)[0]["player"].endswith("/day")
    for bad in ({"day": "http://webcams.windy.com/x"}, {"day": "https://evil.example/x"}, {"day": 5}, "nope", None):
        row = nearby.webcam_rows({"webcams": [{**CAM, "player": bad}]}, 59.9, 10.7)[0]
        assert "player" not in row


async def test_fetch_webcams_asks_for_player_and_hides_the_key(respx_mock, monkeypatch):
    monkeypatch.setenv("WINDY_WEBCAMS_KEY", "secret-key")
    route = respx_mock.get(nearby.WINDY_WEBCAMS).respond(json={"webcams": [CAM]})
    async with httpx.AsyncClient() as http:
        rows = await nearby.fetch_webcams(http, 59.91, 10.75, 20)
    assert rows[0]["title"] == "Harbour"
    params = route.calls[0].request.url.params
    assert params["include"] == "images,urls,location,player" and params["nearby"] == "59.91,10.75,20"
    respx_mock.get(nearby.WINDY_WEBCAMS).respond(status_code=401)
    async with httpx.AsyncClient() as http:
        with pytest.raises(nearby.NearbyError) as e:
            await nearby.fetch_webcams(http, 59.91, 10.75)
    assert "secret-key" not in str(e.value)


async def test_fetch_without_keys_raises_runtime_error(monkeypatch):
    monkeypatch.delenv("WINDY_WEBCAMS_KEY", raising=False)
    monkeypatch.delenv("MAPILLARY_TOKEN", raising=False)
    async with httpx.AsyncClient() as http:
        with pytest.raises(RuntimeError):
            await nearby.fetch_webcams(http, 1, 1)
        with pytest.raises(RuntimeError):
            await nearby.fetch_street_images(http, 1, 1)
