import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import CronPreview from "../../components/CronPreview";

describe("CronPreview", () => {
  it("renders nothing without an expression", () => {
    const { container } = render(<CronPreview expression="" status="valid" />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when idle", () => {
    const { container } = render(<CronPreview expression="* * * * *" status="idle" />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows a checking state", () => {
    render(<CronPreview expression="* * * * *" status="checking" />);
    expect(screen.getByText("Checking schedule…")).toBeInTheDocument();
  });

  it("lists next runs with machine-readable times", () => {
    const runs = ["2026-01-01T09:00:00Z", "2026-01-02T09:00:00Z"];
    render(<CronPreview expression="0 9 * * *" status="valid" nextRuns={runs} />);

    expect(screen.getByText("Next runs:")).toBeInTheDocument();
    const times = screen.getAllByRole("listitem");
    expect(times).toHaveLength(2);
    expect(times[0].querySelector("time")).toHaveAttribute("datetime", runs[0]);
    expect(screen.getByText(/Schedules are evaluated in UTC/)).toBeInTheDocument();
  });

  it("shows the error message and highlights the bad field", () => {
    render(
      <CronPreview
        expression="0 25 * * *"
        status="invalid"
        error={{ message: "hour value '25' is out of range 0-23", position: 2 }}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent("hour value '25' is out of range 0-23");
    const bad = screen.getByText("25");
    expect(bad.className).toContain("text-red-700");
    expect(screen.getByText("0").className).not.toContain("text-red-700");
  });

  it("skips field highlighting when the field count is wrong", () => {
    render(
      <CronPreview
        expression="* * * * * *"
        status="invalid"
        error={{ message: "the seconds field is not supported" }}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("seconds field is not supported");
    expect(screen.queryByText("minute")).not.toBeInTheDocument();
  });

  it("uses a generic message when the error has none", () => {
    render(<CronPreview expression="x" status="invalid" error={null} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Invalid cron expression");
  });

  it("explains when the preview service is unavailable", () => {
    render(<CronPreview expression="* * * * *" status="unavailable" />);
    expect(screen.getByText(/Preview unavailable right now/)).toBeInTheDocument();
  });
});
