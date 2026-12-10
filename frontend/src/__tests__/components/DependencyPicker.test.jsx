import { describe, it, expect, vi, beforeEach } from "vitest";
import { useState } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setupUser } from "../user";
import DependencyPicker from "../../components/DependencyPicker";

const jobs = [
  { id: 1, name: "Job Alpha", is_active: true },
  { id: 2, name: "Job Beta", is_active: true },
  { id: 3, name: "Job Gamma", is_active: true },
  { id: 4, name: "Job Delta", is_active: false },
];

// Behaves like GET /jobs?q=&is_active=true&size=: name contains (case-insensitive), active only.
const mockSearchJobs = vi.fn();
function serverSearch(source) {
  return (q, size) => {
    const term = (q || "").toLowerCase();
    const items = source.filter((j) => j.is_active && j.name.toLowerCase().includes(term)).slice(0, size);
    return Promise.resolve({ items });
  };
}

vi.mock("../../api/jobs", () => ({
  searchJobs: (...args) => mockSearchJobs(...args),
}));

function renderPicker(props = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <DependencyPicker selectedIds={[]} onChange={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
}

// Keeps selectedIds in state, like the Jobs page form does.
function StatefulPicker({ onChange }) {
  const [ids, setIds] = useState([]);
  return (
    <DependencyPicker
      selectedIds={ids}
      onChange={(next) => {
        setIds(next);
        onChange?.(next);
      }}
    />
  );
}

beforeEach(() => {
  mockSearchJobs.mockReset();
  mockSearchJobs.mockImplementation(serverSearch(jobs));
});

describe("DependencyPicker", () => {
  it("renders label and search input", () => {
    renderPicker();
    expect(screen.getByText("Depends On (optional)")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search jobs to add dependency...")).toBeInTheDocument();
  });

  it("does not query the server until opened", () => {
    renderPicker();
    expect(mockSearchJobs).not.toHaveBeenCalled();
  });

  it("shows active jobs from the server on focus", async () => {
    const user = setupUser();
    renderPicker();

    await user.click(screen.getByPlaceholderText("Search jobs to add dependency..."));

    expect(await screen.findByText("Job Alpha")).toBeInTheDocument();
    expect(screen.getByText("Job Beta")).toBeInTheDocument();
    expect(screen.queryByText("Job Delta")).not.toBeInTheDocument(); // inactive
    expect(mockSearchJobs).toHaveBeenCalledWith("", 20, expect.anything());
  });

  it("searches on the server with the entered term", async () => {
    // One input event (paste) keeps this deterministic; debounce timing
    // itself is covered with fake timers in useDebouncedValue.test.jsx.
    const user = setupUser();
    renderPicker();

    const input = screen.getByPlaceholderText("Search jobs to add dependency...");
    await user.click(input);
    await user.paste("Alpha");

    await waitFor(() => expect(screen.queryByText("Job Beta")).not.toBeInTheDocument());
    expect(screen.getByText("Job Alpha")).toBeInTheDocument();
    expect(mockSearchJobs.mock.calls.map((c) => c[0])).toEqual(["", "Alpha"]);
  });

  it("selecting a job reports its id and shows a named chip", async () => {
    const onChange = vi.fn();
    const user = setupUser();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <StatefulPicker onChange={onChange} />
      </QueryClientProvider>,
    );

    await user.click(screen.getByPlaceholderText("Search jobs to add dependency..."));
    await user.click(await screen.findByText("Job Alpha"));

    expect(onChange).toHaveBeenCalledWith([1]);
    expect(screen.getByText(/#1 Job Alpha/)).toBeInTheDocument();
  });

  it("chip falls back to the id when the name is unknown", () => {
    renderPicker({ selectedIds: [7] });
    expect(screen.getByText("#7")).toBeInTheDocument();
    expect(screen.getByLabelText("Remove dependency on job #7")).toBeInTheDocument();
  });

  it("removes a dependency when the chip's X is clicked", async () => {
    const onChange = vi.fn();
    const user = setupUser();
    renderPicker({ selectedIds: [1], onChange });

    await user.click(screen.getByLabelText("Remove dependency on job #1"));

    expect(onChange).toHaveBeenCalledWith([]);
  });

  it("shows max limit message when 3 deps selected", () => {
    renderPicker({ selectedIds: [1, 2, 3] });
    expect(screen.getByText("Maximum 3 dependencies reached")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/Search/)).not.toBeInTheDocument();
  });

  it("excludes already-selected jobs from the dropdown", async () => {
    const user = setupUser();
    renderPicker({ selectedIds: [1] });

    await user.click(screen.getByPlaceholderText("Add another dependency..."));

    expect(await screen.findByText("Job Beta")).toBeInTheDocument();
    expect(screen.queryByText("Job Alpha")).not.toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    mockSearchJobs.mockImplementation(serverSearch([]));
    const user = setupUser();
    renderPicker();

    await user.click(screen.getByPlaceholderText("Search jobs to add dependency..."));

    expect(await screen.findByText("No available jobs")).toBeInTheDocument();
  });

  it("shows an error state when the search fails", async () => {
    mockSearchJobs.mockImplementation(() => Promise.reject(new Error("network")));
    const user = setupUser();
    renderPicker();

    await user.click(screen.getByPlaceholderText("Search jobs to add dependency..."));

    expect(await screen.findByText("Could not load jobs. Try again.")).toBeInTheDocument();
  });

  it("hints when results are capped", async () => {
    const many = Array.from({ length: 25 }, (_, i) => ({ id: i + 1, name: `Job ${i + 1}`, is_active: true }));
    mockSearchJobs.mockImplementation(serverSearch(many));
    const user = setupUser();
    renderPicker();

    await user.click(screen.getByPlaceholderText("Search jobs to add dependency..."));

    expect(await screen.findByText(/Showing the 20 most recent matches/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /#\d+ Job/ })).toHaveLength(20);
  });
});
