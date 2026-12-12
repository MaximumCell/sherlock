/** Public runtime configuration. NEXT_PUBLIC_* values are inlined at build time. */

export type DataMode = "live" | "fixtures";

export interface AppEnv {
  /** Base URL of the Sherlock server (auth, reads, live updates, uploads, commands). */
  apiUrl: string;
  fixturesRequested: boolean;
  isDevelopment: boolean;
  /** Which data layer the app (outside /demo) runs on. */
  mode: DataMode;
  /**
   * Searches need a signed-in account (mirror of the server's REQUIRE_SIGN_IN, default on).
   * The server decides; this only lets the app ask for sign-in before calling it.
   */
  requireSignIn: boolean;
  /** Fixture mode only: act like a deployment that requires sign-in (signed-out demo flow). */
  fixtureRequireSignIn: boolean;
}

export interface RawEnv {
  apiUrl?: string;
  fixtures?: string;
  nodeEnv?: string;
  requireSignIn?: string;
  fixtureRequireSignIn?: string;
}

const isOff = (v: string | undefined) => ["0", "false", "no", "off"].includes((v ?? "").trim().toLowerCase());
const isOn = (v: string | undefined) => ["1", "true", "yes", "on"].includes((v ?? "").trim().toLowerCase());

export function resolveEnv(raw: RawEnv): AppEnv {
  const fixturesRequested = isOn(raw.fixtures);
  return {
    apiUrl: (raw.apiUrl ?? "").trim().replace(/\/+$/, "") || "http://localhost:8000",
    fixturesRequested,
    isDevelopment: raw.nodeEnv === "development",
    mode: fixturesRequested ? "fixtures" : "live",
    requireSignIn: !isOff(raw.requireSignIn),
    fixtureRequireSignIn: isOn(raw.fixtureRequireSignIn),
  };
}

export const env: AppEnv = resolveEnv({
  apiUrl: process.env.NEXT_PUBLIC_API_URL,
  fixtures: process.env.NEXT_PUBLIC_FIXTURES,
  nodeEnv: process.env.NODE_ENV,
  requireSignIn: process.env.NEXT_PUBLIC_REQUIRE_SIGN_IN,
  fixtureRequireSignIn: process.env.NEXT_PUBLIC_FIXTURE_REQUIRE_SIGN_IN,
});
