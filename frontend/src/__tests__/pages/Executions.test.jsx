import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { setupUser } from "../user";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "../../context/ThemeContext";
import { AuthProvider } from "../../context/AuthContext";
import Executions from "../../pages/Executions";

vi.mock("../../api/auth", () => ({
  login: vi.fn(),
  register: vi.fn(),
  getMe: vi.fn().mockResolvedValue({ username: "testuser", email: "test@test.com" }),
  api: {
    get: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

const DEFAULT_EXECUTIONS_PAGE = {
  items: [
    {
      execution_id: "exec-1111",
      job_id: 1,
      status: "SUCCESS",
      attempt: 1,
      started_at: "2024-01-01T10:00:00Z",
      finished_at: "2024-01-01T10:00:05Z",
    },
  ],
  next_cursor: null,
  prev_cursor: null,
  has_more: false,
};

vi.mock("../../api/executions", () => ({
  getExecutions: vi.fn(),
}));

vi.mock("../../hooks/useExecutionWebSocket", () => ({
  useExecutionWebSocket: () => "connected",
}));

function renderExecutions() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ThemeProvider>
          <AuthProvider>
            <Executions />
          </AuthProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("Executions Page", () => {
  // Tests below override getExecutions; restore the default page before each one.
  beforeEach(async () => {
    const { getExecutions } = await import("../../api/executions");
    getExecutions.mockReset();
    getExecutions.mockResolvedValue(DEFAULT_EXECUTIONS_PAGE);
  });

  it("renders page title", () => {
    renderExecutions();
    expect(screen.getByText("Executions")).toBeInTheDocument();
  });

  it("shows WebSocket status", () => {
    renderExecutions();
    expect(screen.getByText("Live")).toBeInTheDocument();
  });

  it("renders status filter dropdown", () => {
    renderExecutions();
    expect(screen.getByText("ALL")).toBeInTheDocument();
    expect(screen.getByText("PENDING")).toBeInTheDocument();
    expect(screen.getByText("RUNNING")).toBeInTheDocument();
    expect(screen.getByText("SUCCESS")).toBeInTheDocument();
    expect(screen.getByText("FAILED")).toBeInTheDocument();
  });

  it("renders execution data after loading", async () => {
    renderExecutions();

    await waitFor(() => {
      expect(screen.getByText("exec-1111")).toBeInTheDocument();
    });
  });

  it("offers each execution's event timeline (it was built but never shown before)", async () => {
    renderExecutions();
    expect(await screen.findByRole("columnheader", { name: "Timeline" })).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Show timeline for / }).length).toBeGreaterThan(0);
  });

  it("changes filter and refetches from the first page", async () => {
    const { getExecutions } = await import("../../api/executions");
    const user = setupUser();
    renderExecutions();

    const select = screen.getByRole("combobox");
    await user.selectOptions(select, "FAILED");

    await waitFor(() => {
      expect(getExecutions).toHaveBeenCalledWith("FAILED", { cursor: null, direction: "next", size: 20 });
    });
  });

  it("Next loads the next page; changing the filter on page 2 restarts at page 1", async () => {
    const { getExecutions } = await import("../../api/executions");
    getExecutions.mockImplementation((status, { cursor }) =>
      Promise.resolve(
        cursor
          ? { items: [{ execution_id: "exec-page-2", job_id: 1, status: "SUCCESS", attempt: 1 }],
              next_cursor: null, prev_cursor: "p1", has_more: false }
          : { items: [{ execution_id: "exec-page-1", job_id: 1, status: "SUCCESS", attempt: 1 }],
              next_cursor: "n1", prev_cursor: null, has_more: true },
      ),
    );
    const user = setupUser();
    renderExecutions();

    await user.click(await screen.findByText("Next"));
    expect(await screen.findByText("exec-page-2")).toBeInTheDocument();
    expect(getExecutions).toHaveBeenLastCalledWith(null, { cursor: "n1", direction: "next", size: 20 });

    await user.selectOptions(screen.getByRole("combobox"), "FAILED");
    await waitFor(() =>
      expect(getExecutions).toHaveBeenLastCalledWith("FAILED", { cursor: null, direction: "next", size: 20 }),
    );
    // The page-2 cursor from the ALL filter was never sent with FAILED.
    expect(getExecutions).not.toHaveBeenCalledWith("FAILED", expect.objectContaining({ cursor: "n1" }));
  });
});
