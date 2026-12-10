import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { setupUser } from "../user";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "../../context/ThemeContext";
import { AuthProvider } from "../../context/AuthContext";
import ScheduleSection from "../../components/Schedule";

vi.mock("../../api/auth", () => ({
  login: vi.fn(),
  register: vi.fn(),
  getMe: vi.fn().mockResolvedValue({ username: "testuser", email: "test@test.com" }),
  api: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
    interceptors: { request: { use: vi.fn() }, response: { use: vi.fn() } },
  },
}));

// Default: no schedule exists
const mockGetSchedule = vi.fn().mockRejectedValue({ response: { status: 404 } });
const mockCreateSchedule = vi.fn().mockResolvedValue({ status: "active" });
const mockPauseSchedule = vi.fn().mockResolvedValue({ status: "paused" });
const mockResumeSchedule = vi.fn().mockResolvedValue({ status: "active" });
const mockDeleteSchedule = vi.fn().mockResolvedValue({ ok: true });
const NEXT_RUNS = ["2026-01-01T09:00:00Z", "2026-01-01T09:10:00Z"];
const mockPreviewSchedule = vi.fn((expr) =>
  Promise.resolve({ cron_expression: expr, next_runs: NEXT_RUNS }),
);

vi.mock("../../api/schedules", () => ({
  getSchedule: (...args) => mockGetSchedule(...args),
  createSchedule: (...args) => mockCreateSchedule(...args),
  pauseSchedule: (...args) => mockPauseSchedule(...args),
  resumeSchedule: (...args) => mockResumeSchedule(...args),
  deleteSchedule: (...args) => mockDeleteSchedule(...args),
  previewSchedule: (...args) => mockPreviewSchedule(...args),
}));

const invalidCron = (message, extra = {}) => ({
  response: {
    status: 400,
    data: { detail: { error_code: "INVALID_CRON", message, ...extra } },
  },
});

function renderSchedule(jobId = 1) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ThemeProvider>
          <AuthProvider>
            <ScheduleSection jobId={jobId} />
          </AuthProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("ScheduleSection - No Schedule", () => {
  it("renders create schedule form when no schedule", async () => {
    renderSchedule();
    await waitFor(() => {
      expect(screen.getByText("Schedule Job")).toBeInTheDocument();
    });
  });

  it("renders interval input and unit dropdown", async () => {
    renderSchedule();
    await waitFor(() => {
      expect(screen.getByPlaceholderText("5")).toBeInTheDocument();
      expect(screen.getByText("Minutes")).toBeInTheDocument();
      expect(screen.getByText("Hours")).toBeInTheDocument();
      expect(screen.getByText("Days")).toBeInTheDocument();
    });
  });

  it("renders max runs input", async () => {
    renderSchedule();
    await waitFor(() => {
      expect(screen.getByPlaceholderText("Max runs (leave empty for unlimited)")).toBeInTheDocument();
    });
  });

  it("shows cron preview when interval is typed", async () => {
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "10");

    await waitFor(() => {
      expect(screen.getByText("*/10 * * * *")).toBeInTheDocument();
    });
  });

  it("shows cron preview for hours", async () => {
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "2");
    await user.selectOptions(screen.getByRole("combobox"), "hours");

    await waitFor(() => {
      expect(screen.getByText("0 */2 * * *")).toBeInTheDocument();
    });
  });

  it("Schedule button is disabled when no interval", async () => {
    renderSchedule();
    await waitFor(() => {
      expect(screen.getByText("Schedule")).toBeDisabled();
    });
  });
});

describe("ScheduleSection - Validation and preview", () => {
  beforeEach(() => {
    mockPreviewSchedule.mockReset();
    mockPreviewSchedule.mockImplementation((expr) =>
      Promise.resolve({ cron_expression: expr, next_runs: NEXT_RUNS }),
    );
    mockCreateSchedule.mockClear();
  });

  it("shows the next run times from the server", async () => {
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "10");

    await waitFor(() => expect(screen.getByTestId("cron-preview")).toBeInTheDocument());
    expect(screen.getAllByRole("listitem")).toHaveLength(NEXT_RUNS.length);
  });

  it("sends the entered interval for preview", async () => {
    // One input event (paste) keeps this deterministic; debounce timing
    // itself is covered with fake timers in useDebouncedValue.test.jsx.
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.click(screen.getByPlaceholderText("5"));
    await user.paste("15");

    await waitFor(() => expect(mockPreviewSchedule).toHaveBeenCalled());
    const sent = mockPreviewSchedule.mock.calls.map((c) => c[0]);
    expect(sent).toEqual(["*/15 * * * *"]);
  });

  it("rejects an out-of-range interval without calling the server", async () => {
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "90");

    expect(await screen.findByRole("alert")).toHaveTextContent("from 1 to 59 for minutes");
    expect(screen.getByText("Schedule")).toBeDisabled();
    expect(mockPreviewSchedule.mock.calls.map((c) => c[0])).not.toContain("*/90 * * * *");
  });

  it("limit follows the selected unit", async () => {
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "30");
    await user.selectOptions(screen.getByRole("combobox"), "hours");

    expect(await screen.findByRole("alert")).toHaveTextContent("from 1 to 23 for hours");
  });

  it("custom mode shows the server's field-level error and blocks saving", async () => {
    mockPreviewSchedule.mockImplementation((expr) =>
      expr === "0 25 * * *"
        ? Promise.reject(
            invalidCron("hour value '25' is out of range 0-23", { field: "hour", position: 2, value: "25" }),
          )
        : Promise.resolve({ cron_expression: expr, next_runs: NEXT_RUNS }),
    );
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByText("Custom cron expression"));
    await user.click(screen.getByLabelText("Custom cron expression"));
    await user.type(screen.getByLabelText("Cron expression"), "0 25 * * *");

    expect(await screen.findByRole("alert")).toHaveTextContent("hour value '25' is out of range 0-23");
    expect(screen.getByLabelText("Cron expression")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Schedule")).toBeDisabled();
  });

  it("custom mode saves the trimmed expression", async () => {
    mockPreviewSchedule.mockImplementation((expr) =>
      Promise.resolve({ cron_expression: expr, next_runs: NEXT_RUNS }),
    );
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByText("Custom cron expression"));
    await user.click(screen.getByLabelText("Custom cron expression"));
    await user.type(screen.getByLabelText("Cron expression"), "  0 9 * * mon-fri  ");
    await waitFor(() => expect(screen.getByTestId("cron-preview")).toBeInTheDocument());

    await user.click(screen.getByText("Schedule"));

    await waitFor(() => expect(mockCreateSchedule).toHaveBeenCalled());
    expect(mockCreateSchedule.mock.calls[0][1]).toEqual({
      cron_expression: "0 9 * * mon-fri",
      max_runs: null,
    });
  });

  it("does not block saving when the preview service fails", async () => {
    mockPreviewSchedule.mockImplementation(() =>
      Promise.reject({ response: { status: 503, data: { detail: "unavailable" } } }),
    );
    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByPlaceholderText("5"));
    await user.type(screen.getByPlaceholderText("5"), "5");

    expect(await screen.findByText(/Preview unavailable right now/)).toBeInTheDocument();
    expect(screen.getByText("Schedule")).toBeEnabled();
  });
});

describe("ScheduleSection - Schedule Exists", () => {
  it("renders schedule status when schedule exists", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 10,
      max_runs: 100,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("ACTIVE")).toBeInTheDocument();
      expect(screen.getByText("Every 5 minutes")).toBeInTheDocument();
    });
  });

  it("shows Pause button when active", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 10,
      max_runs: 100,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("Pause")).toBeInTheDocument();
    });
  });

  it("shows Resume button when paused", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "paused",
      cron_expression: "*/5 * * * *",
      next_run_at: null,
      run_count: 10,
      max_runs: 100,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("Resume")).toBeInTheDocument();
    });
  });

  it("shows run count with max", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 10,
      max_runs: 100,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("10 / 100")).toBeInTheDocument();
    });
  });

  it("shows unlimited when no max_runs", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 10,
      max_runs: null,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("10 (unlimited)")).toBeInTheDocument();
    });
  });

  it("shows Delete button", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 0,
      max_runs: null,
    });

    renderSchedule();

    await waitFor(() => {
      expect(screen.getByText("Delete")).toBeInTheDocument();
    });
  });

  it("opens delete confirm modal", async () => {
    mockGetSchedule.mockResolvedValueOnce({
      status: "active",
      cron_expression: "*/5 * * * *",
      next_run_at: "2024-01-01T12:05:00Z",
      run_count: 0,
      max_runs: null,
    });

    const user = setupUser();
    renderSchedule();

    await waitFor(() => screen.getByText("Delete"));
    await user.click(screen.getByText("Delete"));

    expect(screen.getByText("Delete Schedule")).toBeInTheDocument();
    expect(screen.getByText(/permanently delete the schedule/)).toBeInTheDocument();
  });
});
