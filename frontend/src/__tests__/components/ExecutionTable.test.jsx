import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import ExecutionTable from "../../components/ExecutionTable";
import { mockExecutions } from "../test-utils";
import { setupUser } from "../user";

vi.mock("../../hooks/useEventTimeline", () => ({
  useEventTimeline: vi.fn((executionId) => ({
    data: {
      execution_id: executionId,
      events: [
        { id: 1, event_type: "STARTED", metadata: null, created_at: null },
        { id: 2, event_type: "RECOVERED", metadata: { reason: "heartbeat_lost" }, created_at: null },
        { id: 3, event_type: "SUCCEEDED", metadata: null, created_at: null },
      ],
    },
    isLoading: false,
    isError: false,
  })),
}));

describe("ExecutionTable", () => {
  it("renders all column headers", () => {
    render(<ExecutionTable executions={mockExecutions.items} />);
    expect(screen.getByText("Execution ID")).toBeInTheDocument();
    expect(screen.getByText("Trace ID")).toBeInTheDocument();
    expect(screen.getByText("Job ID")).toBeInTheDocument();
    expect(screen.getByText("Status")).toBeInTheDocument();
    expect(screen.getByText("Attempt")).toBeInTheDocument();
    expect(screen.getByText("Started At")).toBeInTheDocument();
    expect(screen.getByText("Finished At")).toBeInTheDocument();
    expect(screen.getByText("Result")).toBeInTheDocument();
  });

  it("renders execution data", () => {
    render(<ExecutionTable executions={mockExecutions.items} />);
    expect(screen.getByText("SUCCESS")).toBeInTheDocument();
    expect(screen.getByText("FAILED")).toBeInTheDocument();
    expect(screen.getByText("PENDING")).toBeInTheDocument();
    expect(screen.getByText("RUNNING")).toBeInTheDocument();
  });

  it("shows dashes for null dates", () => {
    render(<ExecutionTable executions={[mockExecutions.items[2]]} />);
    // started_at, finished_at = dashes; trace_id = em-dash
    const dashes = screen.getAllByText("-");
    expect(dashes.length).toBe(2); // started_at and finished_at
  });

  it("formats dates correctly", () => {
    render(<ExecutionTable executions={[mockExecutions.items[0]]} />);
    // Should show formatted date strings, not raw ISO
    expect(screen.queryByText("2024-01-01T10:00:00Z")).not.toBeInTheDocument();
  });

  it("shows empty state when no executions", () => {
    render(<ExecutionTable executions={[]} />);
    expect(screen.getByText("No executions found")).toBeInTheDocument();
    expect(screen.getByText("Executions will appear here once jobs start running.")).toBeInTheDocument();
  });

  it("handles null executions", () => {
    render(<ExecutionTable executions={null} />);
    expect(screen.getByText("Execution ID")).toBeInTheDocument();
  });

  it("renders status badges with correct colors", () => {
    render(<ExecutionTable executions={mockExecutions.items} />);
    const success = screen.getByText("SUCCESS");
    expect(success.closest("span")).toHaveClass("text-green-700");

    const failed = screen.getByText("FAILED");
    expect(failed.closest("span")).toHaveClass("text-red-700");

    const pending = screen.getByText("PENDING");
    expect(pending.closest("span")).toHaveClass("text-yellow-700");

    const running = screen.getByText("RUNNING");
    expect(running.closest("span")).toHaveClass("text-blue-700");
  });

  // --- Trace ID column tests ---
  it("renders truncated trace_id with copy button", () => {
    render(<ExecutionTable executions={[mockExecutions.items[0]]} />);
    // First 8 chars of "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    expect(screen.getByText("aaaaaaaa…")).toBeInTheDocument();
    // Copy button should be present
    expect(screen.getByTitle("Copy full trace ID")).toBeInTheDocument();
  });

  it("shows em-dash for null trace_id", () => {
    render(<ExecutionTable executions={[mockExecutions.items[2]]} />);
    // PENDING execution has trace_id: null (Trace ID is the 2nd column)
    const traceCell = screen.getAllByRole("cell")[1];
    expect(traceCell.textContent).toBe("\u2014");
  });

  it("renders copy button for each trace_id", () => {
    // Items 0, 1, 3 have trace_ids; item 2 has null
    render(<ExecutionTable executions={mockExecutions.items} />);
    const copyButtons = screen.getAllByTitle("Copy full trace ID");
    expect(copyButtons.length).toBe(3);
  });

  describe("Result column", () => {
    const base = mockExecutions.items[0];

    it("shows a dash when there is no result", () => {
      render(<ExecutionTable executions={[{ ...base, result: null }]} />);
      expect(screen.queryByTestId("execution-result")).not.toBeInTheDocument();
      expect(screen.getAllByText("—").length).toBeGreaterThan(0);
    });

    it("shows a short preview and expands to the full result", async () => {
      const user = setupUser();
      const result = { expression: "2+3", result: 5 };
      render(<ExecutionTable executions={[{ ...base, result }]} />);
      const toggle = screen.getByRole("button", { name: JSON.stringify(result) });
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      await user.click(toggle);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByTestId("execution-result").textContent).toBe(JSON.stringify(result, null, 2));
      await user.click(toggle);
      expect(screen.queryByTestId("execution-result")).not.toBeInTheDocument();
    });

    it("truncates long previews", () => {
      render(<ExecutionTable executions={[{ ...base, result: { body: "x".repeat(500) } }]} />);
      const toggle = screen.getByTitle("Show full result");
      expect(toggle.textContent.length).toBe(41);
      expect(toggle.textContent.endsWith("…")).toBe(true);
    });

    it("renders third-party content as text, never as HTML", async () => {
      const user = setupUser();
      const evil = '<img src=x onerror="alert(1)"><script>alert(2)</script>';
      const { container } = render(
        <ExecutionTable executions={[{ ...base, result: { status_code: 200, body: evil } }]} />,
      );
      await user.click(screen.getByTitle("Show full result"));
      expect(container.querySelector("img")).toBeNull();
      expect(container.querySelector("script")).toBeNull();
      expect(screen.getByTestId("execution-result").textContent).toContain("<script>");
    });

    it("shows plain string results as-is", () => {
      render(<ExecutionTable executions={[{ ...base, result: "done" }]} />);
      expect(screen.getByRole("button", { name: "done" })).toBeInTheDocument();
    });
  });

  describe("Timeline toggle", () => {
    const rows = mockExecutions.items;

    it("is off by default (compact tables such as the dashboard)", () => {
      render(<ExecutionTable executions={rows} />);
      expect(screen.queryByText("Timeline")).not.toBeInTheDocument();
    });

    it("expands the event history under the row and collapses it again", async () => {
      const user = setupUser();
      render(<ExecutionTable executions={rows} showTimeline />);
      const id = rows[0].execution_id;
      const toggle = screen.getByRole("button", { name: `Show timeline for ${id}` });
      expect(toggle).toHaveAttribute("aria-expanded", "false");

      await user.click(toggle);
      expect(screen.getByText("Recovered (worker lost)")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: `Hide timeline for ${id}` })).toHaveAttribute("aria-expanded", "true");

      await user.click(screen.getByRole("button", { name: `Hide timeline for ${id}` }));
      expect(screen.queryByText("Recovered (worker lost)")).not.toBeInTheDocument();
    });

    it("opening another row's timeline closes the first", async () => {
      const user = setupUser();
      render(<ExecutionTable executions={rows} showTimeline />);
      await user.click(screen.getByRole("button", { name: `Show timeline for ${rows[0].execution_id}` }));
      await user.click(screen.getByRole("button", { name: `Show timeline for ${rows[1].execution_id}` }));
      expect(screen.getAllByText("Event Timeline")).toHaveLength(1);
      expect(screen.getByRole("button", { name: `Show timeline for ${rows[0].execution_id}` })).toBeInTheDocument();
    });
  });
});
