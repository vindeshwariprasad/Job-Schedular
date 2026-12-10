import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { setupUser } from "../user";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "../../context/ThemeContext";
import { AuthProvider } from "../../context/AuthContext";
import Jobs from "../../pages/Jobs";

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

const DEFAULT_JOBS_PAGE = {
  items: [
    { id: 1, name: "Test Job", task_type: "api_call", rate_limit_per_min: 60, is_active: true, priority: "MEDIUM", depends_on_job_ids: [], depends_on_jobs: [] },
  ],
  next_cursor: null,
  prev_cursor: null,
  has_more: false,
};

vi.mock("../../api/jobs", () => ({
  getJobs: vi.fn(),
  searchJobs: vi.fn().mockResolvedValue({ items: [] }),
  createJob: vi.fn().mockResolvedValue({ id: 2, name: "New Job" }),
  getJob: vi.fn(),
  deleteJob: vi.fn(),
  getJobDependents: vi.fn().mockResolvedValue({ dependents: [] }),
}));

function renderJobs() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ThemeProvider>
          <AuthProvider>
            <Jobs />
          </AuthProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("Jobs Page", () => {
  // Tests below override getJobs; restore the default page before each one.
  beforeEach(async () => {
    const { getJobs } = await import("../../api/jobs");
    getJobs.mockReset();
    getJobs.mockResolvedValue(DEFAULT_JOBS_PAGE);
  });

  it("first load requests the first page and hides pagination for a single page", async () => {
    const { getJobs } = await import("../../api/jobs");
    renderJobs();
    expect(await screen.findByText("Test Job")).toBeInTheDocument();
    expect(getJobs).toHaveBeenCalledWith({ cursor: null, direction: "next", size: 20 });
    expect(screen.queryByRole("navigation", { name: "Pagination" })).not.toBeInTheDocument();
  });

  it("Next and Previous move through pages using the cursors", async () => {
    const { getJobs } = await import("../../api/jobs");
    const job = (id, name) => ({ id, name, task_type: "math", rate_limit_per_min: 60, is_active: true,
                                 priority: "MEDIUM", depends_on_job_ids: [], depends_on_jobs: [] });
    getJobs.mockImplementation(({ cursor, direction }) =>
      Promise.resolve(
        cursor && direction === "next"
          ? { items: [job(1, "Older Job")], next_cursor: null, prev_cursor: "p2", has_more: false }
          : { items: [job(2, "Newer Job")], next_cursor: "n1", prev_cursor: null, has_more: true },
      ),
    );
    const user = setupUser();
    renderJobs();

    await user.click(await screen.findByText("Next"));
    expect(await screen.findByText("Older Job")).toBeInTheDocument();
    expect(screen.getByText(/Page 2/)).toBeInTheDocument();

    await user.click(screen.getByText("Previous"));
    expect(await screen.findByText("Newer Job")).toBeInTheDocument();
    expect(getJobs).toHaveBeenLastCalledWith({ cursor: "p2", direction: "prev", size: 20 });
  });

  it("renders page title", async () => {
    renderJobs();
    expect(screen.getByText("Jobs")).toBeInTheDocument();
  });

  it("renders create job form", () => {
    renderJobs();
    expect(screen.getByPlaceholderText("Job name")).toBeInTheDocument();
    expect(screen.getByText("Create Job")).toBeInTheDocument();
  });

  it("renders task type dropdown with all options", () => {
    renderJobs();
    expect(screen.getByText("API Call")).toBeInTheDocument();
    expect(screen.getByText("String Manipulation")).toBeInTheDocument();
    expect(screen.getByText("Math")).toBeInTheDocument();
  });

  it("shows API call fields by default", () => {
    renderJobs();
    expect(screen.getByText("GET")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("https://example.com/api/endpoint")).toBeInTheDocument();
  });

  it("shows string manipulation field when selected", async () => {
    const user = setupUser();
    renderJobs();

    const taskSelect = screen.getAllByRole("combobox")[0];
    await user.selectOptions(taskSelect, "string_manipulation");

    expect(screen.getByPlaceholderText("Enter any text to uppercase")).toBeInTheDocument();
  });

  it("shows math field when selected", async () => {
    const user = setupUser();
    renderJobs();

    const taskSelect = screen.getAllByRole("combobox")[0];
    await user.selectOptions(taskSelect, "math");

    expect(screen.getByPlaceholderText("2 + 3 * (4 - 1)")).toBeInTheDocument();
  });

  it("renders rate limit input with default value 60", () => {
    renderJobs();
    expect(screen.getByPlaceholderText("Rate limit / min")).toHaveValue(60);
  });

  it("renders priority dropdown with all options", () => {
    renderJobs();
    expect(screen.getByText("High Priority")).toBeInTheDocument();
    expect(screen.getByText("Medium Priority")).toBeInTheDocument();
    expect(screen.getByText("Low Priority")).toBeInTheDocument();
  });

  it("renders HTTP method dropdown for API Call", () => {
    renderJobs();
    expect(screen.getByText("GET")).toBeInTheDocument();
    expect(screen.getByText("POST")).toBeInTheDocument();
    expect(screen.getByText("PUT")).toBeInTheDocument();
    expect(screen.getByText("DELETE")).toBeInTheDocument();
  });

  it("renders dependency picker", () => {
    renderJobs();
    expect(screen.getByText("Depends On (optional)")).toBeInTheDocument();
  });

  it("renders jobs table after loading", async () => {
    renderJobs();

    await waitFor(() => {
      expect(screen.getByText("Test Job")).toBeInTheDocument();
    });
  });

  it("allows filling and submitting the create form", async () => {
    const { createJob } = await import("../../api/jobs");
    const user = setupUser();
    renderJobs();

    await user.type(screen.getByPlaceholderText("Job name"), "New API Job");
    await user.type(screen.getByPlaceholderText("https://example.com/api/endpoint"), "https://test.com/api");
    await user.click(screen.getByText("Create Job"));

    await waitFor(() => {
      expect(createJob).toHaveBeenCalled();
    });
  });
});
