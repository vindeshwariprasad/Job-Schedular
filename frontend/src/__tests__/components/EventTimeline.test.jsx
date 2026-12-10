import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import EventTimeline from "../../components/EventTimeline";

// Mock the hook
const mockUseEventTimeline = vi.fn();
vi.mock("../../hooks/useEventTimeline", () => ({
  useEventTimeline: (...args) => mockUseEventTimeline(...args),
}));

const mockEvents = {
  execution_id: "exec-abc",
  events: [
    {
      id: 1,
      event_type: "CREATED",
      metadata: { job_id: 1, schedule_id: 5 },
      created_at: "2024-01-01T10:00:00Z",
    },
    {
      id: 2,
      event_type: "STARTED",
      metadata: { job_id: 1, attempt: 1 },
      created_at: "2024-01-01T10:00:01Z",
    },
    {
      id: 3,
      event_type: "SUCCEEDED",
      metadata: { job_id: 1, duration: 2.5 },
      created_at: "2024-01-01T10:00:03Z",
    },
  ],
};

describe("EventTimeline", () => {
  beforeEach(() => {
    mockUseEventTimeline.mockReset();
    // Default return for when hook is called with null executionId
    mockUseEventTimeline.mockReturnValue({
      data: null,
      isLoading: false,
      isError: false,
    });
  });

  it("renders nothing when no executionId", () => {
    const { container } = render(<EventTimeline executionId={null} />);
    expect(container.innerHTML).toBe("");
  });

  it("shows loading state", () => {
    mockUseEventTimeline.mockReturnValue({
      data: null,
      isLoading: true,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    expect(screen.getByText("Loading events...")).toBeInTheDocument();
  });

  it("shows error state", () => {
    mockUseEventTimeline.mockReturnValue({
      data: null,
      isLoading: false,
      isError: true,
    });
    render(<EventTimeline executionId="exec-abc" />);
    expect(
      screen.getByText("Failed to load event timeline.")
    ).toBeInTheDocument();
  });

  it("shows empty state when no events", () => {
    mockUseEventTimeline.mockReturnValue({
      data: { execution_id: "exec-abc", events: [] },
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    expect(screen.getByText("No events recorded.")).toBeInTheDocument();
  });

  it("renders all event types with labels", () => {
    mockUseEventTimeline.mockReturnValue({
      data: mockEvents,
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    expect(screen.getByText("Created")).toBeInTheDocument();
    expect(screen.getByText("Started")).toBeInTheDocument();
    expect(screen.getByText("Succeeded")).toBeInTheDocument();
  });

  it("renders timeline heading", () => {
    mockUseEventTimeline.mockReturnValue({
      data: mockEvents,
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    expect(screen.getByText("Event Timeline")).toBeInTheDocument();
  });

  it("shows 'Show details' for events with metadata", () => {
    mockUseEventTimeline.mockReturnValue({
      data: mockEvents,
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    const buttons = screen.getAllByText("Show details");
    expect(buttons.length).toBe(3);
  });

  it("expands metadata when clicking 'Show details'", () => {
    mockUseEventTimeline.mockReturnValue({
      data: mockEvents,
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-abc" />);
    const buttons = screen.getAllByText("Show details");
    fireEvent.click(buttons[0]);

    expect(screen.getByText("Hide details")).toBeInTheDocument();
    // Should show the JSON content
    expect(screen.getByText(/job_id/)).toBeInTheDocument();
  });

  it("renders all event type variants", () => {
    const allTypes = {
      execution_id: "exec-all",
      events: [
        { id: 1, event_type: "CREATED", metadata: null, created_at: null },
        { id: 2, event_type: "STARTED", metadata: null, created_at: null },
        { id: 3, event_type: "SUCCEEDED", metadata: null, created_at: null },
        { id: 4, event_type: "FAILED", metadata: null, created_at: null },
        { id: 5, event_type: "RETRYING", metadata: null, created_at: null },
        {
          id: 6,
          event_type: "RATE_LIMITED",
          metadata: null,
          created_at: null,
        },
        { id: 7, event_type: "BLOCKED", metadata: null, created_at: null },
        { id: 8, event_type: "DLQ", metadata: null, created_at: null },
        { id: 9, event_type: "REPLAYED", metadata: null, created_at: null },
        { id: 10, event_type: "RECOVERED", metadata: null, created_at: null },
        { id: 11, event_type: "WEBHOOK_SENT", metadata: null, created_at: null },
        { id: 12, event_type: "WEBHOOK_FAILED", metadata: null, created_at: null },
      ],
    };

    mockUseEventTimeline.mockReturnValue({
      data: allTypes,
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-all" />);

    expect(screen.getByText("Created")).toBeInTheDocument();
    expect(screen.getByText("Started")).toBeInTheDocument();
    expect(screen.getByText("Succeeded")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getByText("Retrying")).toBeInTheDocument();
    expect(screen.getByText("Rate Limited")).toBeInTheDocument();
    expect(screen.getByText("Blocked")).toBeInTheDocument();
    expect(screen.getByText("Dead Letter Queue")).toBeInTheDocument();
    expect(screen.getByText("Replayed")).toBeInTheDocument();
    expect(screen.getByText("Recovered (worker lost)")).toBeInTheDocument();
    expect(screen.getByText("Webhook delivered")).toBeInTheDocument();
    expect(screen.getByText("Webhook failed")).toBeInTheDocument();
    expect(screen.queryByText("Unknown")).not.toBeInTheDocument();
  });

  it("hides details button for events without metadata", () => {
    mockUseEventTimeline.mockReturnValue({
      data: {
        execution_id: "exec-no-meta",
        events: [
          { id: 1, event_type: "CREATED", metadata: null, created_at: null },
        ],
      },
      isLoading: false,
      isError: false,
    });
    render(<EventTimeline executionId="exec-no-meta" />);
    expect(screen.queryByText("Show details")).not.toBeInTheDocument();
  });
});
