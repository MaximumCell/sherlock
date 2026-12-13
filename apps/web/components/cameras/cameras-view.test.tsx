import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DataSourceProvider } from "@/components/providers/data-provider";
import { createFixtureDataSource } from "@/lib/data/fixtures";
import { GatewayError } from "@/lib/data/gateway";
import type { DataSource, SessionInfo } from "@/lib/data/types";
import { toNearbyResult, type NearbyResult } from "@/lib/nearby";
import { onSignInRequest } from "@/lib/sign-in-prompt";
import { CamerasView } from "./cameras-view";

vi.mock("next/navigation", () => ({
  usePathname: () => "/cameras",
  useRouter: () => ({ push: () => undefined, replace: () => undefined }),
  useSearchParams: () => new URLSearchParams(),
}));

const PLAYER = "https://webcams.windy.com/webcams/public/embed/player/7/day";

function answer(over: Record<string, unknown> = {}): NearbyResult {
  return toNearbyResult({
    place: { label: "Oslo, Norway", lat: 59.91, lon: 10.75 },
    webcams: [
      { id: "7", title: "Harbour", url: "https://www.windy.com/webcams/7", city: "Oslo", distance_km: 1.2, player: PLAYER, latitude: 59.9, longitude: 10.7 },
      { id: "8", title: "Old square", url: "https://www.windy.com/webcams/8", city: "Oslo", distance_km: 2.5 },
    ],
    webcams_status: "ok",
    street_images: [{ id: "i1", url: "https://www.mapillary.com/app/?pKey=i1", captured_on: "2024-06-14", distance_km: 0.1 }],
    street_status: "ok",
    links: { openstreetmap: "https://www.openstreetmap.org/?mlat=59.91&mlon=10.75" },
    attribution: ["Webcams provided by windy.com", "Street-level images from Mapillary"],
    ...over,
  });
}

function setup(opts: { anonymous?: boolean; nearby?: DataSource["nearby"] }) {
  const base = createFixtureDataSource({ latencyMs: 0, tickMs: 0 });
  const session: SessionInfo = { userId: "u", anonymous: opts.anonymous ?? false, email: opts.anonymous ? null : "a@b.co" };
  const nearby = vi.fn(opts.nearby ?? (async () => answer()));
  const ds: DataSource = { ...base, getSession: async () => session, nearby };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DataSourceProvider ds={ds}>
        <CamerasView />
      </DataSourceProvider>
    </QueryClientProvider>,
  );
  return { nearby };
}

async function look(text = "Oslo") {
  await userEvent.type(await screen.findByLabelText("Place"), text);
  await userEvent.click(screen.getByRole("button", { name: "Look around" }));
}

beforeEach(() => vi.stubGlobal("navigator", { ...navigator, geolocation: undefined }));
afterEach(() => vi.unstubAllGlobals());

describe("CamerasView", () => {
  it("asks a signed-out visitor to sign in instead of showing the form", async () => {
    const { nearby } = setup({ anonymous: true });
    const asked = vi.fn();
    const off = onSignInRequest(asked);
    expect(await screen.findByText("Sign in to look at live cameras")).toBeInTheDocument();
    expect(screen.queryByLabelText("Place")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(asked).toHaveBeenCalled();
    expect(nearby).not.toHaveBeenCalled();
    off();
  });

  it("shows loading, then the place, webcams, street images, links and attribution", async () => {
    let release: (r: NearbyResult) => void = () => undefined;
    const { nearby } = setup({ nearby: () => new Promise((res) => (release = res)) });
    await look();
    expect(await screen.findByRole("status", { name: "Looking around" })).toBeInTheDocument();
    expect(nearby).toHaveBeenCalledWith({ q: "Oslo", radiusKm: 15 });
    release(answer());
    expect(await screen.findByRole("heading", { name: "Oslo, Norway" })).toBeInTheDocument();
    const cams = within(screen.getByRole("list", { name: "Public webcams nearby" }));
    expect(cams.getByText("Harbour")).toBeInTheDocument();
    expect(cams.getByText("Oslo · 1.2 km away")).toBeInTheDocument();
    expect(cams.getByRole("button", { name: "Watch" })).toBeInTheDocument();
    expect(cams.getByRole("link", { name: /Open live view/ })).toHaveAttribute("href", "https://www.windy.com/webcams/8");
    expect(screen.getByRole("link", { name: /Open in Mapillary/ })).toHaveAttribute("href", "https://www.mapillary.com/app/?pKey=i1");
    const mine = screen.getAllByRole("link", { name: "OpenStreetMap" }).map((a) => a.getAttribute("href"));
    expect(mine.some((h) => h?.includes("mlat=59.91"))).toBe(true);
    expect(screen.getByText("Webcams provided by windy.com")).toBeInTheDocument();
    expect(screen.getByText("Street-level images from Mapillary")).toBeInTheDocument();
  });

  it("opens the player in a dialog when a camera has one", async () => {
    setup({});
    await look();
    await userEvent.click(await screen.findByRole("button", { name: "Watch" }));
    const dialog = await screen.findByRole("dialog");
    const frame = within(dialog).getByTitle("Harbour player");
    expect(frame).toHaveAttribute("src", PLAYER);
    expect(frame.getAttribute("sandbox")).not.toContain("allow-top-navigation");
  });

  it("says plainly when nothing is listed, a section is not set up, or a service failed", async () => {
    setup({ nearby: async () => answer({ webcams: [], webcams_status: "none", street_images: [], street_status: "unavailable" }) });
    await look();
    expect(await screen.findByText(/No public webcams are listed within 15 km/)).toBeInTheDocument();
    expect(screen.getByText(/Street-level images are not set up on this server/)).toBeInTheDocument();
  });

  it("shows an error section without hiding the other one", async () => {
    setup({ nearby: async () => answer({ webcams: [], webcams_status: "error" }) });
    await look();
    expect(await screen.findByText(/The webcam service did not answer/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open in Mapillary/ })).toBeInTheDocument();
  });

  it("shows the server's message when the lookup fails, and retries", async () => {
    const fn = vi.fn<DataSource["nearby"]>().mockRejectedValueOnce(new GatewayError(404, "We could not find that place."));
    fn.mockResolvedValue(answer());
    setup({ nearby: fn });
    await look("zzz");
    expect(await screen.findByRole("alert")).toHaveTextContent("We could not find that place.");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Oslo, Norway" })).toBeInTheDocument();
  });

  it("uses the browser location only when the button is pressed", async () => {
    const getCurrentPosition = vi.fn((ok: PositionCallback) =>
      ok({ coords: { latitude: 59.9139, longitude: 10.7522 } } as GeolocationPosition),
    );
    vi.stubGlobal("navigator", { ...navigator, geolocation: { getCurrentPosition } });
    const { nearby } = setup({});
    await screen.findByLabelText("Place");
    expect(getCurrentPosition).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: /Use my location/ }));
    await waitFor(() => expect(nearby).toHaveBeenCalledWith({ lat: 59.9139, lon: 10.7522, radiusKm: 15 }));
  });

  it("explains when the location cannot be read", async () => {
    vi.stubGlobal("navigator", {
      ...navigator,
      geolocation: { getCurrentPosition: (_ok: PositionCallback, fail: PositionErrorCallback) => fail({ code: 1 } as GeolocationPositionError) },
    });
    const { nearby } = setup({});
    await userEvent.click(await screen.findByRole("button", { name: /Use my location/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("We could not get your location");
    expect(nearby).not.toHaveBeenCalled();
  });
});
