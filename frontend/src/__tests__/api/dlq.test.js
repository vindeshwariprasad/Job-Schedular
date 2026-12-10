import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../api/auth", () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
    patch: vi.fn(),
  },
}));

describe("DLQ API", () => {
  let getDLQ, replayDLQ, api;

  beforeEach(async () => {
    vi.resetModules();
    const authMod = await import("../../api/auth");
    api = authMod.api;
    const mod = await import("../../api/dlq");
    getDLQ = mod.getDLQ;
    replayDLQ = mod.replayDLQ;
  });

  it("getDLQ sends cursor and direction when navigating", async () => {
    api.get.mockResolvedValue({ data: { items: [] } });

    await getDLQ({ cursor: "xyz", direction: "next", size: 10 });

    expect(api.get).toHaveBeenCalledWith("/admin/dlq", {
      params: { size: 10, cursor: "xyz", direction: "next" },
    });
  });

  it("getDLQ first page sends only size", async () => {
    api.get.mockResolvedValue({ data: { items: [] } });

    await getDLQ();

    expect(api.get).toHaveBeenCalledWith("/admin/dlq", { params: { size: 20 } });
  });

  it("replayDLQ calls POST with execution ID", async () => {
    api.post.mockResolvedValue({ data: { status: "replayed" } });

    const result = await replayDLQ("exec-123");

    expect(api.post).toHaveBeenCalledWith("/admin/dlq/exec-123/replay");
    expect(result.status).toBe("replayed");
  });
});
