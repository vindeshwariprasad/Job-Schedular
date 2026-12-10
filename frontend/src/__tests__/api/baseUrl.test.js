import { describe, it, expect, vi, afterEach } from "vitest";

// Regression: the default used to be http://localhost:8000/api/v1, so the
// production build called the user's own machine instead of going through
// nginx's /api proxy (and failed whenever the API wasn't published on 8000).
describe("API base URL", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it("defaults to the same-origin path /api/v1", async () => {
    vi.stubEnv("VITE_API_URL", "");
    vi.resetModules();
    const { api, API_BASE_URL } = await import("../../api/auth");
    expect(API_BASE_URL).toBe("/api/v1");
    expect(api.defaults.baseURL).toBe("/api/v1");
  });

  it("never points at localhost by default", async () => {
    vi.stubEnv("VITE_API_URL", "");
    vi.resetModules();
    const { API_BASE_URL } = await import("../../api/auth");
    expect(API_BASE_URL).not.toMatch(/localhost|127\.0\.0\.1/);
  });

  it("VITE_API_URL overrides it for split-origin deployments", async () => {
    vi.stubEnv("VITE_API_URL", "https://api.example.com/api/v1");
    vi.resetModules();
    const { api } = await import("../../api/auth");
    expect(api.defaults.baseURL).toBe("https://api.example.com/api/v1");
  });
});
