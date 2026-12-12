import { describe, expect, it } from "vitest";
import { resolveEnv } from "./env";

describe("resolveEnv", () => {
  it("runs live unless fixtures are requested", () => {
    expect(resolveEnv({}).mode).toBe("live");
    expect(resolveEnv({ fixtures: "1" }).mode).toBe("fixtures");
    expect(resolveEnv({ fixtures: "true" }).mode).toBe("fixtures");
    expect(resolveEnv({ fixtures: "0" }).mode).toBe("live");
  });
  it("trims the API url and defaults to localhost", () => {
    expect(resolveEnv({ apiUrl: " https://api.example.com/// " }).apiUrl).toBe("https://api.example.com");
    expect(resolveEnv({}).apiUrl).toBe("http://localhost:8000");
  });
  it("requires sign-in unless switched off", () => {
    expect(resolveEnv({}).requireSignIn).toBe(true);
    expect(resolveEnv({ requireSignIn: "off" }).requireSignIn).toBe(false);
    expect(resolveEnv({ fixtureRequireSignIn: "1" }).fixtureRequireSignIn).toBe(true);
  });
});
