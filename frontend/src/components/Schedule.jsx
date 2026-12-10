import { useState } from "react";
import {
  useSchedule,
  useCreateSchedule,
  usePauseSchedule,
  useResumeSchedule,
  useDeleteSchedule,
  useSchedulePreview,
} from "../hooks/useSchedules";
import { useDebouncedValue } from "../hooks/useDebouncedValue";
import { getApiErrorDetail } from "../utils/apiError";
import ConfirmModal from "./ConfirmModal";
import CronPreview from "./CronPreview";
import { UNIT_LIMITS, buildCron, describeCron } from "../utils/cron";

const PREVIEW_DEBOUNCE_MS = 300;

/** Map the preview query to the state CronPreview renders. */
function previewState(expression, debounced, query) {
  if (!expression) return { status: "idle" };
  // Still typing, or the request for the current text hasn't returned yet.
  if (expression !== debounced || query.isPending) return { status: "checking" };
  if (query.isError) {
    const detail = getApiErrorDetail(query.error);
    if (query.error?.response?.status === 400 && detail?.error_code === "INVALID_CRON") {
      return { status: "invalid", error: detail };
    }
    // Network error, 429, 5xx: don't block saving; the server validates on save.
    return { status: "unavailable" };
  }
  return { status: "valid", nextRuns: query.data?.next_runs ?? [] };
}

export default function ScheduleSection({ jobId }) {
  const [repeatInterval, setRepeatInterval] = useState("");
  const [unit, setUnit] = useState("minutes");
  const [customMode, setCustomMode] = useState(false);
  const [customCron, setCustomCron] = useState("");
  const [maxRuns, setMaxRuns] = useState("");
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);

  const { data: schedule } = useSchedule(jobId);
  const createMutation = useCreateSchedule();
  const pauseMutation = usePauseSchedule();
  const resumeMutation = useResumeSchedule();
  const deleteMutation = useDeleteSchedule();

  // The expression that would be saved right now ("" when incomplete).
  const candidate = customMode ? customCron.trim() : buildCron(repeatInterval, unit) || "";
  const debouncedCandidate = useDebouncedValue(candidate, PREVIEW_DEBOUNCE_MS);
  const previewQuery = useSchedulePreview(schedule ? "" : debouncedCandidate);
  const preview = previewState(candidate, debouncedCandidate, previewQuery);

  const intervalOutOfRange =
    !customMode && repeatInterval !== "" && !buildCron(repeatInterval, unit);

  const handleSchedule = () => {
    const cron = candidate;
    if (!cron || preview.status === "invalid") return;

    createMutation.mutate({
      jobId,
      cron_expression: cron,
      max_runs: maxRuns ? parseInt(maxRuns, 10) : null,
    });
  };

  const handlePause = () => pauseMutation.mutate(jobId);
  const handleResume = () => resumeMutation.mutate(jobId);
  const handleDelete = () => {
    deleteMutation.mutate(jobId, {
      onSuccess: () => setShowDeleteConfirm(false),
    });
  };

  // Schedule exists — show status and controls
  if (schedule) {
    const statusColors = {
      active: "bg-green-50 dark:bg-green-900/30 text-green-700 dark:text-green-400 border border-green-200 dark:border-green-800",
      paused: "bg-yellow-50 dark:bg-yellow-900/30 text-yellow-700 dark:text-yellow-400 border border-yellow-200 dark:border-yellow-800",
      completed: "bg-gray-100 dark:bg-gray-800 text-gray-600 dark:text-gray-400 border border-gray-200 dark:border-gray-700",
    };

    return (
      <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4 space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="font-semibold text-gray-900 dark:text-white">Schedule</h2>
          <span
            className={`px-2.5 py-1 rounded-full text-xs font-semibold ${
              statusColors[schedule.status] || "bg-gray-100 dark:bg-gray-800"
            }`}
          >
            {schedule.status.toUpperCase()}
          </span>
        </div>

        <div className="grid grid-cols-2 gap-3 text-sm">
          <div>
            <span className="text-gray-500 dark:text-gray-400">Repeat:</span>{" "}
            <span className="font-medium text-gray-900 dark:text-white">
              {describeCron(schedule.cron_expression)}
            </span>
          </div>
          <div>
            <span className="text-gray-500 dark:text-gray-400">Next Run:</span>{" "}
            <span className="text-gray-900 dark:text-white">
              {schedule.next_run_at
                ? new Date(schedule.next_run_at).toLocaleString()
                : "—"}
            </span>
          </div>
          <div>
            <span className="text-gray-500 dark:text-gray-400">Runs:</span>{" "}
            <span className="text-gray-900 dark:text-white">
              {schedule.run_count}
              {schedule.max_runs ? ` / ${schedule.max_runs}` : " (unlimited)"}
            </span>
          </div>
        </div>

        <div className="flex gap-2">
          {schedule.status === "active" && (
            <button
              onClick={handlePause}
              disabled={pauseMutation.isPending}
              className="bg-yellow-500 hover:bg-yellow-600 text-white px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50 transition-colors"
            >
              {pauseMutation.isPending ? "Pausing..." : "Pause"}
            </button>
          )}

          {schedule.status === "paused" && (
            <button
              onClick={handleResume}
              disabled={resumeMutation.isPending}
              className="bg-green-600 hover:bg-green-700 text-white px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50 transition-colors"
            >
              {resumeMutation.isPending ? "Resuming..." : "Resume"}
            </button>
          )}

          <button
            onClick={() => setShowDeleteConfirm(true)}
            disabled={deleteMutation.isPending}
            className="bg-red-600 hover:bg-red-700 text-white px-4 py-2 rounded-lg text-sm font-medium disabled:opacity-50 transition-colors"
          >
            {deleteMutation.isPending ? "Deleting..." : "Delete"}
          </button>
        </div>

        <ConfirmModal
          open={showDeleteConfirm}
          title="Delete Schedule"
          message="This will permanently delete the schedule. The job itself will not be affected."
          confirmLabel={deleteMutation.isPending ? "Deleting..." : "Delete"}
          variant="danger"
          loading={deleteMutation.isPending}
          onConfirm={handleDelete}
          onCancel={() => setShowDeleteConfirm(false)}
        />
      </div>
    );
  }

  // No schedule — show creation form
  const inputClass =
    "border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-900 dark:text-white rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-blue-500";

  return (
    <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4 space-y-3">
      <h2 className="font-semibold text-gray-900 dark:text-white">Schedule Job</h2>

      <label className="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
        <input
          type="checkbox"
          checked={customMode}
          onChange={(e) => setCustomMode(e.target.checked)}
          className="rounded"
        />
        Custom cron expression
      </label>

      {customMode ? (
        <div className="space-y-1">
          <input
            type="text"
            aria-label="Cron expression"
            placeholder="0 9 * * mon-fri"
            maxLength={100}
            spellCheck={false}
            autoComplete="off"
            value={customCron}
            onChange={(e) => setCustomCron(e.target.value)}
            aria-invalid={preview.status === "invalid"}
            className={`${inputClass} w-full font-mono ${
              preview.status === "invalid" ? "border-red-400 dark:border-red-600" : ""
            }`}
          />
          <p className="text-xs text-gray-400 dark:text-gray-500">
            5 fields: minute hour day-of-month month day-of-week, or @hourly / @daily / @weekly /
            @monthly. Times are UTC.
          </p>
        </div>
      ) : (
        <>
          <div className="flex gap-2">
            <span className="text-sm text-gray-600 dark:text-gray-400 self-center whitespace-nowrap">
              Run every
            </span>
            <input
              type="number"
              placeholder="5"
              min="1"
              max={UNIT_LIMITS[unit]}
              value={repeatInterval}
              onChange={(e) => setRepeatInterval(e.target.value)}
              aria-invalid={intervalOutOfRange}
              className={`${inputClass} w-24`}
            />
            <select
              value={unit}
              onChange={(e) => setUnit(e.target.value)}
              className={inputClass}
            >
              <option value="minutes">Minutes</option>
              <option value="hours">Hours</option>
              <option value="days">Days</option>
            </select>
          </div>

          {intervalOutOfRange && (
            <p role="alert" className="text-xs text-red-600 dark:text-red-400">
              Enter a whole number from 1 to {UNIT_LIMITS[unit]} for {unit}.
            </p>
          )}

          {candidate && (
            <p className="text-xs text-gray-400 dark:text-gray-500">
              Cron: <span className="font-mono">{candidate}</span>
            </p>
          )}
        </>
      )}

      <CronPreview
        expression={candidate}
        status={preview.status}
        nextRuns={preview.nextRuns}
        error={preview.error}
      />

      <input
        type="number"
        placeholder="Max runs (leave empty for unlimited)"
        min="1"
        value={maxRuns}
        onChange={(e) => setMaxRuns(e.target.value)}
        className="border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-900 dark:text-white rounded-lg px-3 py-2 w-full focus:outline-none focus:ring-2 focus:ring-blue-500"
      />

      <button
        onClick={handleSchedule}
        disabled={createMutation.isPending || !candidate || preview.status === "invalid"}
        className="bg-blue-600 hover:bg-blue-700 text-white px-4 py-2 rounded-lg font-medium disabled:opacity-50 transition-colors"
      >
        {createMutation.isPending ? "Scheduling..." : "Schedule"}
      </button>
    </div>
  );
}
