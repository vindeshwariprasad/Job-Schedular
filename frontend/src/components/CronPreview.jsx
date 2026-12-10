const FIELD_LABELS = ["minute", "hour", "day", "month", "weekday"];

const RUN_FORMAT = {
  weekday: "short",
  year: "numeric",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
};

function localTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "your local time";
  } catch {
    return "your local time";
  }
}

/**
 * Show the 5 cron fields with the invalid one highlighted.
 * Only rendered when the expression has exactly 5 fields and the server
 * told us which position is wrong.
 */
function CronFields({ expression, badPosition }) {
  const fields = expression.trim().split(/\s+/);
  if (fields.length !== 5) return null;

  return (
    <div className="flex flex-wrap gap-1.5" aria-hidden="true">
      {fields.map((field, i) => {
        const bad = i + 1 === badPosition;
        return (
          <div key={i} className="flex flex-col items-center">
            <span
              className={`font-mono text-xs px-2 py-0.5 rounded ${
                bad
                  ? "bg-red-100 dark:bg-red-900/40 text-red-700 dark:text-red-300 ring-1 ring-red-400"
                  : "bg-gray-100 dark:bg-gray-800 text-gray-700 dark:text-gray-300"
              }`}
            >
              {field}
            </span>
            <span className={`text-[10px] ${bad ? "text-red-600 dark:text-red-400" : "text-gray-400"}`}>
              {FIELD_LABELS[i]}
            </span>
          </div>
        );
      })}
    </div>
  );
}

/**
 * Presentational preview of a cron schedule.
 *
 * Props:
 *  - expression: the expression the user is editing ("" hides the preview)
 *  - status: "idle" | "checking" | "valid" | "invalid" | "unavailable"
 *  - nextRuns: ISO strings (UTC) when valid
 *  - error: `{ message, position }` when invalid
 */
export default function CronPreview({ expression, status, nextRuns = [], error = null }) {
  if (!expression || status === "idle") return null;

  if (status === "checking") {
    return (
      <p className="text-xs text-gray-400 dark:text-gray-500" aria-live="polite">
        Checking schedule…
      </p>
    );
  }

  if (status === "invalid") {
    return (
      <div className="space-y-1.5" data-testid="cron-preview-error">
        <CronFields expression={expression} badPosition={error?.position} />
        <p role="alert" className="text-xs text-red-600 dark:text-red-400">
          {error?.message || "Invalid cron expression"}
        </p>
      </div>
    );
  }

  if (status === "unavailable") {
    return (
      <p className="text-xs text-gray-400 dark:text-gray-500">
        Preview unavailable right now; the schedule will still be validated when you save.
      </p>
    );
  }

  return (
    <div className="text-xs text-gray-600 dark:text-gray-400 space-y-1" data-testid="cron-preview">
      <p className="font-medium">Next runs:</p>
      <ul className="space-y-0.5">
        {nextRuns.map((run) => (
          <li key={run} className="font-mono">
            <time dateTime={run}>{new Date(run).toLocaleString(undefined, RUN_FORMAT)}</time>
          </li>
        ))}
      </ul>
      <p className="text-gray-400 dark:text-gray-500">
        Shown in {localTimeZone()}. Schedules are evaluated in UTC.
      </p>
    </div>
  );
}
