import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "../../context/ThemeContext";
import { AuthProvider } from "../../context/AuthContext";
import JobDetail from "../../pages/JobDetail";

vi.mock("../../api/auth", () => ({
  login: vi.fn(),
  register: vi.fn(),
  getMe: vi.fn().mockResolvedValue({ username: "testuser", email: "test@test.com" }),
  api: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
    patch: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

vi.mock("../../api/jobs", () => ({
  getJobs: vi.fn(),
  createJob: vi.fn(),
  getJob: vi.fn().mockResolvedValue({
    id: 1,
    name: "Test Job",
    task_type: "api_call",
    payload: { url: "https://example.com", method: "GET" },
    rate_limit_per_min: 60,
    is_active: true,
    priority: "HIGH",
    depends_on_job_ids: [2, 3],
    depends_on_jobs: [
      { id: 2, name: "Parent Job A" },
      { id: 3, name: "Parent Job B" },
    ],
  }),
  deleteJob: vi.fn().mockResolvedValue({ ok: true }),
  getJobDependents: vi.fn().mockResolvedValue({ dependents: [] }),
}));

vi.mock("../../api/schedules", () => ({
  getSchedule: vi.fn().mockRejectedValue({ response: { status: 404 } }),
  createSchedule: vi.fn(),
  pauseSchedule: vi.fn(),
  resumeSchedule: vi.fn(),
  deleteSchedule: vi.fn(),
}));

function renderJobDetail() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/jobs/1"]}>
        <ThemeProvider>
          <AuthProvider>
            <Routes>
              <Route path="/jobs/:jobId" element={<JobDetail />} />
              <Route path="/jobs" element={<div>Jobs List</div>} />
            </Routes>
          </AuthProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("JobDetail Page", () => {
  it("renders job details after loading", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Job #1")).toBeInTheDocument();
    });

    expect(screen.getByText("Test Job")).toBeInTheDocument();
    expect(screen.getByText("api_call")).toBeInTheDocument();
    expect(screen.getByText("60 / min")).toBeInTheDocument();
  });

  it("shows Active status badge", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Active")).toBeInTheDocument();
    });
  });

  it("shows priority badge", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("HIGH")).toBeInTheDocument();
    });
  });

  it("renders payload viewer", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Payload")).toBeInTheDocument();
    });
  });

  it("renders delete button", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Delete Job")).toBeInTheDocument();
    });
  });

  it("renders dependency chips for parent jobs", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Dependencies:")).toBeInTheDocument();
    });

    expect(screen.getByText(/#2 Parent Job A/)).toBeInTheDocument();
    expect(screen.getByText(/#3 Parent Job B/)).toBeInTheDocument();
  });

  it("opens delete dialog on delete click", async () => {
    const user = userEvent.setup();
    renderJobDetail();

    await waitFor(() => screen.getByText("Delete Job"));
    await user.click(screen.getByText("Delete Job"));

    await waitFor(() => {
      expect(screen.getByText(/Delete Job #1/)).toBeInTheDocument();
    });
    expect(screen.getByText(/permanently delete/)).toBeInTheDocument();
  });

  it("renders schedule section", async () => {
    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Schedule Job")).toBeInTheDocument();
    });
  });

  it("renders webhook URL when present", async () => {
    const { getJob } = await import("../../api/jobs");
    getJob.mockResolvedValueOnce({
      id: 1,
      name: "Webhook Job",
      task_type: "api_call",
      payload: { url: "https://example.com", method: "GET" },
      rate_limit_per_min: 60,
      is_active: true,
      priority: "MEDIUM",
      depends_on_job_ids: [],
      depends_on_jobs: [],
      webhook_url: "https://hooks.slack.com/services/xxx",
    });

    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("Webhook:")).toBeInTheDocument();
    });
    expect(screen.getByText("https://hooks.slack.com/services/xxx")).toBeInTheDocument();
  });

  it("does not render webhook section when webhook_url is null", async () => {
    const { getJob } = await import("../../api/jobs");
    getJob.mockResolvedValueOnce({
      id: 1,
      name: "No Webhook Job",
      task_type: "api_call",
      payload: { url: "https://example.com", method: "GET" },
      rate_limit_per_min: 60,
      is_active: true,
      priority: "MEDIUM",
      depends_on_job_ids: [],
      depends_on_jobs: [],
      webhook_url: null,
    });

    renderJobDetail();

    await waitFor(() => {
      expect(screen.getByText("No Webhook Job")).toBeInTheDocument();
    });
    expect(screen.queryByText("Webhook:")).not.toBeInTheDocument();
  });
});
