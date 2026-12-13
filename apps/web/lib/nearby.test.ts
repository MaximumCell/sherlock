import { describe, expect, it } from "vitest";
import { isWindyPlayer, nearbyPath, toNearbyResult } from "./nearby";

const PLAYER = "https://webcams.windy.com/webcams/public/embed/player/7/day";

describe("toNearbyResult", () => {
  it("maps the server answer and keeps only safe urls", () => {
    const r = toNearbyResult({
      place: { label: "Oslo, Norway", lat: 59.91, lon: 10.75 },
      webcams: [
        { id: "7", title: "Harbour", url: "https://www.windy.com/webcams/7", thumbnail: "https://x.test/t.jpg", city: "Oslo", distance_km: 1.2, player: PLAYER, latitude: 59.9, longitude: 10.7 },
        { id: "8", title: "Evil", url: "javascript:alert(1)", player: "https://evil.example/p", thumbnail: "http://x.test/t.jpg" },
        { title: "no id" },
      ],
      webcams_status: "ok",
      street_images: [{ id: "i1", url: "https://www.mapillary.com/app/?pKey=i1", captured_on: "2024-06-14", distance_km: 0.1 }, { id: "i2", url: "ftp://nope" }],
      street_status: "none",
      links: { mapillary: "https://www.mapillary.com/app/?lat=1&lng=2&z=16", openstreetmap: "http://insecure" },
      attribution: ["Webcams provided by windy.com", 5],
    });
    expect(r.place).toEqual({ label: "Oslo, Norway", lat: 59.91, lon: 10.75 });
    expect(r.webcams).toHaveLength(2);
    expect(r.webcams[0]).toMatchObject({ player: PLAYER, distanceKm: 1.2, point: { lat: 59.9, lon: 10.7 } });
    expect(r.webcams[1]).toMatchObject({ url: null, player: null, thumbnail: null });
    expect(r.streetImages.map((i) => i.id)).toEqual(["i1"]);
    expect(r.streetStatus).toBe("none");
    expect(r.links).toEqual([{ key: "mapillary", label: "Mapillary", url: "https://www.mapillary.com/app/?lat=1&lng=2&z=16" }]);
    expect(r.attribution).toEqual(["Webcams provided by windy.com"]);
  });

  it("treats an unusable answer as an error in both sections", () => {
    const r = toNearbyResult(null);
    expect(r.webcamsStatus).toBe("error");
    expect(r.streetStatus).toBe("error");
    expect(r.webcams).toEqual([]);
  });
});

describe("isWindyPlayer", () => {
  it("accepts only https windy.com pages", () => {
    expect(isWindyPlayer(PLAYER)).toBe(true);
    expect(isWindyPlayer("http://webcams.windy.com/x")).toBe(false);
    expect(isWindyPlayer("https://windy.com.evil.example/x")).toBe(false);
    expect(isWindyPlayer(null)).toBe(false);
  });
});

describe("nearbyPath", () => {
  it("sends a place text, or a rounded point, and a non-default radius", () => {
    expect(nearbyPath({ q: " Eiffel Tower " })).toBe("/geo/nearby?q=Eiffel+Tower");
    expect(nearbyPath({ lat: 48.8584, lon: 2.2945, radiusKm: 30 })).toBe("/geo/nearby?lat=48.86&lon=2.29&radius_km=30");
    expect(nearbyPath({ q: "x", lat: 1, lon: 2, radiusKm: 15 })).toBe("/geo/nearby?q=x");
  });
});
