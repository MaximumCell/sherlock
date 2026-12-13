/** Sample answer for the live cameras page in fixture mode (fictional, nothing is fetched). */
import { GatewayError } from "../gateway";
import { DEMO_PLACES } from "./geo";
import { toNearbyResult, type NearbyQuery, type NearbyResult } from "../../nearby";

const r2 = (v: number) => Math.round(v * 100) / 100;

export function fixtureNearby(query: NearbyQuery): NearbyResult {
  let lat: number;
  let lon: number;
  let label: string;
  const text = query.q?.trim().toLowerCase();
  if (text) {
    const hit = DEMO_PLACES.find(
      (p) => p.label.toLowerCase().includes(text) || text.includes(p.label.toLowerCase()),
    );
    if (!hit) throw new GatewayError(404, "We could not find that place.");
    lat = hit.lat;
    lon = hit.lon;
    label = hit.detail ? `${hit.label}, ${hit.detail}` : hit.label;
  } else if (typeof query.lat === "number" && typeof query.lon === "number") {
    lat = r2(query.lat);
    lon = r2(query.lon);
    label = `${lat.toFixed(2)}, ${lon.toFixed(2)}`;
  } else {
    throw new GatewayError(400, "Give a place name (q) or a point (lat and lon), not both and not neither.");
  }
  return toNearbyResult({
    place: { label, lat, lon },
    webcams: [
      {
        id: "demo-cam-1",
        title: "Riverside promenade (sample)",
        url: "https://www.windy.com/webcams",
        city: label.split(",")[0],
        distance_km: 0.8,
        provider: "Windy Webcams",
        latitude: r2(lat + 0.004),
        longitude: r2(lon + 0.006),
      },
      {
        id: "demo-cam-2",
        title: "Old town square (sample)",
        url: "https://www.windy.com/webcams",
        city: label.split(",")[0],
        distance_km: 3.4,
        provider: "Windy Webcams",
        latitude: r2(lat - 0.02),
        longitude: r2(lon + 0.03),
      },
    ],
    webcams_status: "ok",
    street_images: [
      {
        id: "demo-img-1",
        url: "https://www.mapillary.com/app/",
        captured_on: "2024-06-14",
        distance_km: 0.12,
        latitude: lat,
        longitude: lon,
      },
    ],
    street_status: "ok",
    links: {
      openstreetmap: `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=16/${lat}/${lon}`,
      google_maps: `https://www.google.com/maps/search/?api=1&query=${lat},${lon}`,
      google_street_view: `https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=${lat},${lon}`,
      mapillary: `https://www.mapillary.com/app/?lat=${lat}&lng=${lon}&z=16`,
    },
    attribution: ["Webcams provided by windy.com", "Street-level images from Mapillary"],
  });
}
