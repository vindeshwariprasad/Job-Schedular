import { useState } from "react";
import { useEventTimeline } from "../hooks/useEventTimeline";

const eventConfig = {
  CREATED: {
    dot: "bg-gray-400",
    text: "text-gray-700 dark:text-gray-300",
    label: "Created",
  },
  STARTED: {
    dot: "bg-blue-400",
    text: "text-blue-700 dark:text-blue-300",
    label: "Started",
  },
  SUCCEEDED: {
    dot: "bg-green-400",
    text: "text-green-700 dark:text-green-300",
    label: "Succeeded",
  },
  FAILED: {
    dot: "bg-red-400",
    text: "text-red-700 dark:text-red-300",
    label: "Failed",
  },
  RETRYING: {
    dot: "bg-yellow-400",
    text: "text-yellow-700 dark:text-yellow-300",
    label: "Retrying",
  },
  RATE_LIMITED: {
    dot: "bg-orange-400",
    text: "text-orange-700 dark:text-orange-300",
    label: "Rate Limited",
  },
  BLOCKED: {
    dot: "bg-purple-400",
    text: "text-purple-700 dark:text-purple-300",
    label: "Blocked",
  },
  DLQ: {
    dot: "bg-red-600",
    text: "text-red-800 dark:text-red-300",
    label: "Dead Letter Queue",
  },
  REPLAYED: {
    dot: "bg-teal-400",
    text: "text-teal-700 dark:text-teal-300",
    label: "Replayed",
  },
  RECOVERED: {
    dot: "bg-amber-500",
    text: "text-amber-700 dark:text-amber-300",
    label: "Recovered (worker lost)",
  },
  WEBHOOK_SENT: {
    dot: "bg-emerald-400",
    text: "text-emerald-700 dark:text-emerald-300",
    label: "Webhook delivered",
  },
  WEBHOOK_FAILED: {
    dot: "bg-rose-400",
    text: "text-rose-700 dark:text-rose-300",
    label: "Webhook failed",
  },
};

const defaultConfig = {
  dot: "bg-gray-400",
  text: "text-gray-600 dark:text-gray-400",
  label: "Unknown",
};

function formatTime(isoString) {
  if (!isoString) return "";
  const d = new Date(isoString);
  return d.toLocaleString();
}

export default function EventTimeline({ executionId }) {
  const { data, isLoading, isError } = useEventTimeline(executionId);
  const [expandedId, setExpandedId] = useState(null);

  if (!executionId) return null;

  if (isLoading) {
    return (
      <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
        <p className="text-sm text-gray-500 dark:text-gray-400">
          Loading events...
        </p>
      </div>
    );
  }

  if (isError) {
    return (
      <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
        <p className="text-sm text-red-500">Failed to load event timeline.</p>
      </div>
    );
  }

  const events = data?.events || [];

  if (events.length === 0) {
    return (
      <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
        <h3 className="text-sm font-semibold text-gray-700 dark:text-gray-300 mb-2">
          Event Timeline
        </h3>
        <p className="text-sm text-gray-400">No events recorded.</p>
      </div>
    );
  }

  return (
    <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
      <h3 className="text-sm font-semibold text-gray-700 dark:text-gray-300 mb-4">
        Event Timeline
      </h3>
      <div className="relative pl-6">
        {/* Vertical line */}
        <div className="absolute left-2.5 top-1 bottom-1 w-px bg-gray-200 dark:bg-gray-700" />

        <div className="space-y-4">
          {events.map((event) => {
            const config = eventConfig[event.event_type] || defaultConfig;
            const isExpanded = expandedId === event.id;

            return (
              <div key={event.id} className="relative">
                {/* Dot */}
                <div
                  className={`absolute -left-3.5 top-1.5 w-3 h-3 rounded-full ring-2 ring-white dark:ring-gray-900 ${config.dot}`}
                />

                {/* Content */}
                <div>
                  <div className="flex items-center gap-2">
                    <span
                      className={`text-sm font-medium ${config.text}`}
                    >
                      {config.label}
                    </span>
                    <span className="text-xs text-gray-400 dark:text-gray-500">
                      {formatTime(event.created_at)}
                    </span>
                  </div>

                  {event.metadata && (
                    <button
                      onClick={() =>
                        setExpandedId(isExpanded ? null : event.id)
                      }
                      className="mt-1 text-xs text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 cursor-pointer"
                    >
                      {isExpanded ? "Hide details" : "Show details"}
                    </button>
                  )}

                  {isExpanded && event.metadata && (
                    <pre className="mt-1 p-2 text-xs bg-gray-50 dark:bg-gray-800 rounded border border-gray-200 dark:border-gray-700 overflow-x-auto">
                      {JSON.stringify(event.metadata, null, 2)}
                    </pre>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}
