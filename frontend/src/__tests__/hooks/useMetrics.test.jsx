import { describe, it, expect } from "vitest";
import { parseMetric, selectMetrics } from "../../hooks/useMetrics";

// Tests the REAL parsing code (previously a copy of it lived in this file, so
// a bug in the hook could never fail these tests).
describe("useMetrics - parseMetric / selectMetrics", () => {
  const metricsText = `# HELP job_executions_total Total
# TYPE job_executions_total counter
job_executions_total 500
# HELP job_success_total Total
# TYPE job_success_total counter
job_success_total 400
# HELP job_failure_total Total
# TYPE job_failure_total counter
job_failure_total 80
# HELP job_dlq_total Total
# TYPE job_dlq_total counter
job_dlq_total 20
# HELP queue_ready_size Size
# TYPE queue_ready_size gauge
queue_ready_size 5
# HELP queue_processing_size Size
# TYPE queue_processing_size gauge
queue_processing_size 3
# HELP queue_failed_size Size
# TYPE queue_failed_size gauge
queue_failed_size 2
`;

  it("parses job_executions_total", () => {
    expect(parseMetric(metricsText, "job_executions_total")).toBe(500);
  });

  it("parses job_success_total", () => {
    expect(parseMetric(metricsText, "job_success_total")).toBe(400);
  });

  it("parses job_failure_total", () => {
    expect(parseMetric(metricsText, "job_failure_total")).toBe(80);
  });

  it("parses job_dlq_total", () => {
    expect(parseMetric(metricsText, "job_dlq_total")).toBe(20);
  });

  it("parses queue_ready_size", () => {
    expect(parseMetric(metricsText, "queue_ready_size")).toBe(5);
  });

  it("parses queue_processing_size", () => {
    expect(parseMetric(metricsText, "queue_processing_size")).toBe(3);
  });

  it("parses queue_failed_size", () => {
    expect(parseMetric(metricsText, "queue_failed_size")).toBe(2);
  });

  it("returns 0 for missing metric", () => {
    expect(parseMetric(metricsText, "nonexistent_metric")).toBe(0);
  });

  it("returns 0 for empty text", () => {
    expect(parseMetric("", "job_executions_total")).toBe(0);
  });

  it("parses decimal values", () => {
    expect(parseMetric("some_metric 3.14", "some_metric")).toBe(3.14);
  });

  const withPriorities = metricsText + `# HELP queue_ready_priority_size Per priority
# TYPE queue_ready_priority_size gauge
queue_ready_priority_size{priority="high"} 4.0
queue_ready_priority_size{priority="medium"} 2.0
queue_ready_priority_size{priority="low"} 1.0
`;

  it("parses a labelled sample (per-priority ready queues)", () => {
    expect(parseMetric(withPriorities, "queue_ready_priority_size", '{priority="high"}')).toBe(4);
    expect(parseMetric(withPriorities, "queue_ready_priority_size", '{priority="low"}')).toBe(1);
  });

  it("an unlabelled name doesn't accidentally match a labelled sample", () => {
    expect(parseMetric(withPriorities, "queue_ready_priority_size")).toBe(0);
  });

  it("selectMetrics returns the per-priority counts the dashboard cards show", () => {
    const m = selectMetrics(withPriorities);
    expect([m.readyHigh, m.readyMedium, m.readyLow]).toEqual([4, 2, 1]);
    expect(m.queueReady).toBe(5);
  });

  it("missing per-priority samples read as 0", () => {
    const m = selectMetrics(metricsText);
    expect([m.readyHigh, m.readyMedium, m.readyLow]).toEqual([0, 0, 0]);
  });
});
