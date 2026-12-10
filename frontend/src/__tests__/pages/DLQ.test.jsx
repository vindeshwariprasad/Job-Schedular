import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { setupUser } from "../user";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "../../context/ThemeContext";
import { AuthProvider } from "../../context/AuthContext";
import DLQ from "../../pages/DLQ";

vi.mock("../../api/auth", () => ({
  login: vi.fn(),
  register: vi.fn(),
  getMe: vi.fn().mockResolvedValue({ username: "testuser", email: "test@test.com" }),
  api: {
    get: vi.fn(),
    post: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

const DEFAULT_DLQ_PAGE = {
  items: [
    {
      id: 1,
      execution_id: "dlq-aaaa-bbbb-cccc-dddddddddddd",
      job_id: 1,
      error: "Timeout error",
      payload: { job_id: 1 },
      failed_at: "2024-01-01T12:00:00Z",
    },
  ],
  next_cursor: null,
  prev_cursor: null,
  has_more: false,
};

vi.mock("../../api/dlq", () => ({
  getDLQ: vi.fn(),
}));

// The total comes from user-stats, not from the (single) page of entries.
vi.mock("../../api/metrics", () => ({
  fetchUserStats: vi.fn(),
}));

const DEFAULT_STATS = {
  total_executions: 900, success: 700, failed: 200,
  dlq: 137, dlq_jobs_affected: 12, dlq_latest_failure: "2026-06-01T12:00:00Z",
};

function renderDLQ() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ThemeProvider>
          <AuthProvider>
            <DLQ />
          </AuthProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("DLQ Page", () => {
  // Tests below override getDLQ; restore the default page before each one.
  beforeEach(async () => {
    const { getDLQ } = await import("../../api/dlq");
    getDLQ.mockReset();
    getDLQ.mockResolvedValue(DEFAULT_DLQ_PAGE);
    const { fetchUserStats } = await import("../../api/metrics");
    fetchUserStats.mockReset();
    fetchUserStats.mockResolvedValue(DEFAULT_STATS);
  });

  it("Jobs Affected and Latest Failure describe the whole DLQ, not the page on screen", async () => {
    // The page shows 1 entry (job 1, failed 2024); the whole DLQ has 12 jobs, latest 2026-06-01.
    renderDLQ();

    const jobs = await screen.findByText("Jobs Affected");
    await waitFor(() => expect(jobs.closest("div")).toHaveTextContent("12"));
    const latest = screen.getByText("Latest Failure").closest("div");
    expect(latest).toHaveTextContent(new Date("2026-06-01T12:00:00Z").toLocaleString());
  });

  it("empty DLQ shows None for latest failure", async () => {
    const { fetchUserStats } = await import("../../api/metrics");
    fetchUserStats.mockResolvedValue({ ...DEFAULT_STATS, dlq: 0, dlq_jobs_affected: 0, dlq_latest_failure: null });
    const { getDLQ } = await import("../../api/dlq");
    getDLQ.mockResolvedValue({ items: [], next_cursor: null, prev_cursor: null, has_more: false });
    renderDLQ();

    const latest = await screen.findByText("Latest Failure");
    await waitFor(() => expect(latest.closest("div")).toHaveTextContent("None"));
  });

  it("stats show a placeholder (not 'None') while user-stats is loading", async () => {
    const { fetchUserStats } = await import("../../api/metrics");
    fetchUserStats.mockImplementation(() => new Promise(() => {})); // never resolves
    renderDLQ();

    const latest = await screen.findByText("Latest Failure");
    expect(latest.closest("div")).toHaveTextContent("—");
    expect(latest.closest("div")).not.toHaveTextContent("None");
  });

  it("renders page title and description", () => {
    renderDLQ();
    expect(screen.getByText("Dead Letter Queue")).toBeInTheDocument();
    expect(screen.getByText(/Failed executions that exceeded retry limits/)).toBeInTheDocument();
  });

  it("renders stats cards after loading", async () => {
    renderDLQ();

    await waitFor(() => {
      expect(screen.getByText("Total Failed")).toBeInTheDocument();
      expect(screen.getByText("Jobs Affected")).toBeInTheDocument();
      expect(screen.getByText("Latest Failure")).toBeInTheDocument();
    });
  });

  it("total failed is the real DLQ total from user-stats, not the page size", async () => {
    renderDLQ();

    const label = await screen.findByText("Total Failed");
    await waitFor(() => expect(label.closest("div")).toHaveTextContent("137"));
  });

  it("Next loads older entries using the cursor", async () => {
    const { getDLQ } = await import("../../api/dlq");
    getDLQ.mockImplementation(({ cursor } = {}) =>
      Promise.resolve(
        cursor
          ? { items: [{ id: 1, execution_id: "older", job_id: 1, error: "Older error", payload: {},
                        failed_at: "2024-01-01T11:00:00Z" }], next_cursor: null, prev_cursor: "p", has_more: false }
          : { items: [{ id: 2, execution_id: "newer", job_id: 1, error: "Newer error", payload: {},
                        failed_at: "2024-01-01T12:00:00Z" }], next_cursor: "n", prev_cursor: null, has_more: true },
      ),
    );
    const user = setupUser();
    renderDLQ();

    await user.click(await screen.findByText("Next"));

    expect(await screen.findByText("Older error")).toBeInTheDocument();
    expect(getDLQ).toHaveBeenLastCalledWith({ cursor: "n", direction: "next", size: 20 });
  });

  it("renders DLQ entries", async () => {
    renderDLQ();

    await waitFor(() => {
      expect(screen.getByText("Timeout error")).toBeInTheDocument();
    });
  });

  it("shows replay button for entries", async () => {
    renderDLQ();

    await waitFor(() => {
      expect(screen.getByText("Replay")).toBeInTheDocument();
    });
  });

  it("a failed request shows an error with Retry, never an 'empty DLQ'", async () => {
    const { getDLQ } = await import("../../api/dlq");
    getDLQ.mockReset();
    getDLQ.mockRejectedValueOnce(new Error("Network Error")).mockResolvedValue(DEFAULT_DLQ_PAGE);
    const user = setupUser();
    renderDLQ();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load the dead letter queue.");
    expect(screen.queryByText("No failed executions")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/dlq-aaaa/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
