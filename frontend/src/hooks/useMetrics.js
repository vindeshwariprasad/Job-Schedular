import { useQuery } from "@tanstack/react-query";
import { fetchMetrics } from "../api/metrics";

const escapeRegex = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/**
 * Value of one sample in Prometheus text format, e.g.
 * parseMetric(text, "queue_ready_priority_size", '{priority="high"}').
 * Missing samples read as 0.
 */
export function parseMetric(text, name, labels = "") {
  const regex = new RegExp(`^${escapeRegex(name + labels)}\\s+(\\d+(\\.\\d+)?)$`, "m");
  const match = text.match(regex);
  return match ? Number(match[1]) : 0;
}

const priority = (raw, level) => parseMetric(raw, "queue_ready_priority_size", `{priority="${level}"}`);

/** Turn the worker's Prometheus text into the numbers the dashboard shows. */
export function selectMetrics(raw) {
  return {
    executions: parseMetric(raw, "job_executions_total"),
    success: parseMetric(raw, "job_success_total"),
    failures: parseMetric(raw, "job_failure_total"),
    dlq: parseMetric(raw, "job_dlq_total"),
    queueReady: parseMetric(raw, "queue_ready_size"),
    queueProcessing: parseMetric(raw, "queue_processing_size"),
    queueFailed: parseMetric(raw, "queue_failed_size"),
    // Per-priority ready queues (a labelled gauge). Previously never read, so
    // the dashboard's High / Medium / Low cards always showed 0.
    readyHigh: priority(raw, "high"),
    readyMedium: priority(raw, "medium"),
    readyLow: priority(raw, "low"),
  };
}

export function useMetrics() {
  return useQuery({
    queryKey: ["metrics"],
    queryFn: fetchMetrics,
    refetchInterval: 5000,
    select: selectMetrics,
  });
}
