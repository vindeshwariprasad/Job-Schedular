import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("../../api/auth", () => ({
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
    patch: vi.fn(),
  },
}));

describe("Executions API", () => {
  let getExecutions, api;

  beforeEach(async () => {
    vi.resetModules();
    const authMod = await import("../../api/auth");
    api = authMod.api;
    const mod = await import("../../api/executions");
    getExecutions = mod.getExecutions;
  });

  it("getExecutions sends status filter with cursor", async () => {
    api.get.mockResolvedValue({ data: { items: [] } });

    await getExecutions("FAILED", { cursor: "c1", direction: "next", size: 20 });

    expect(api.get).toHaveBeenCalledWith("/admin/dlq/executions", {
      params: { size: 20, cursor: "c1", direction: "next", status: "FAILED" },
    });
  });

  it("getExecutions omits status when null", async () => {
    api.get.mockResolvedValue({ data: { items: [] } });

    await getExecutions(null);

    expect(api.get).toHaveBeenCalledWith("/admin/dlq/executions", {
      params: { size: 20 },
    });
  });

  it("getExecutions first page (used by the dashboard) sends no cursor", async () => {
    api.get.mockResolvedValue({ data: { items: [] } });

    await getExecutions("PENDING");

    expect(api.get).toHaveBeenCalledWith("/admin/dlq/executions", {
      params: { size: 20, status: "PENDING" },
    });
  });
});
