import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import ExecutionTable from "../../components/ExecutionTable";
import { mockExecutions } from "../test-utils";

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
    // PENDING execution has trace_id: null
    expect(screen.getByText("\u2014")).toBeInTheDocument();
  });

  it("renders copy button for each trace_id", () => {
    // Items 0, 1, 3 have trace_ids; item 2 has null
    render(<ExecutionTable executions={mockExecutions.items} />);
    const copyButtons = screen.getAllByTitle("Copy full trace ID");
    expect(copyButtons.length).toBe(3);
  });
});
