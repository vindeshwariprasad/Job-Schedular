import React from "react";
import {
  useReactTable,
  getCoreRowModel,
  flexRender,
} from "@tanstack/react-table";
import EventTimeline from "./EventTimeline";

const statusConfig = {
  PENDING: {
    dot: "bg-yellow-400",
    text: "text-yellow-700 dark:text-yellow-400",
    bg: "bg-yellow-50 dark:bg-yellow-900/30",
    border: "border-yellow-200 dark:border-yellow-800",
  },
  RUNNING: {
    dot: "bg-blue-400",
    text: "text-blue-700 dark:text-blue-400",
    bg: "bg-blue-50 dark:bg-blue-900/30",
    border: "border-blue-200 dark:border-blue-800",
  },
  SUCCESS: {
    dot: "bg-green-400",
    text: "text-green-700 dark:text-green-400",
    bg: "bg-green-50 dark:bg-green-900/30",
    border: "border-green-200 dark:border-green-800",
  },
  FAILED: {
    dot: "bg-red-400",
    text: "text-red-700 dark:text-red-400",
    bg: "bg-red-50 dark:bg-red-900/30",
    border: "border-red-200 dark:border-red-800",
  },
};

function StatusBadge({ status }) {
  const config = statusConfig[status] || statusConfig.PENDING;
  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold border ${config.bg} ${config.text} ${config.border}`}>
      <span className={`w-1.5 h-1.5 rounded-full ${config.dot}`} />
      {status}
    </span>
  );
}

const PREVIEW_CHARS = 40;

// Results can be third-party API responses: always rendered as text (React
// escapes it), never as HTML.
function ResultCell({ value }) {
  const [open, setOpen] = React.useState(false);
  if (value === null || value === undefined) {
    return <span className="text-gray-400">&mdash;</span>;
  }
  const compact = typeof value === "string" ? value : JSON.stringify(value);
  const full = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const preview = compact.length > PREVIEW_CHARS ? `${compact.slice(0, PREVIEW_CHARS)}…` : compact;
  return (
    <div className="max-w-xs">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        title={open ? "Hide full result" : "Show full result"}
        className="font-mono text-xs text-left text-gray-700 dark:text-gray-300 hover:underline break-all"
      >
        {preview}
      </button>
      {open && (
        <pre
          data-testid="execution-result"
          className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all rounded bg-gray-50 dark:bg-gray-800 p-2 text-xs"
        >
          {full}
        </pre>
      )}
    </div>
  );
}

// showTimeline: adds a per-row "Timeline" toggle that expands the execution's
// event history (started, retries, recovered, webhook events...) under the row.
export default function ExecutionTable({ executions, showTimeline = false }) {
  const [openId, setOpenId] = React.useState(null);

  const columns = React.useMemo(
    () => [
      {
        header: "Execution ID",
        accessorKey: "execution_id",
      },
      {
        header: "Trace ID",
        accessorKey: "trace_id",
        cell: ({ getValue }) => {
          const value = getValue();
          if (!value) return <span className="text-gray-400">&mdash;</span>;
          return (
            <span className="inline-flex items-center gap-1.5 font-mono text-xs">
              <span title={value}>{value.substring(0, 8)}&hellip;</span>
              <button
                onClick={() => navigator.clipboard.writeText(value)}
                className="p-0.5 rounded hover:bg-gray-100 dark:hover:bg-gray-700 text-gray-400 hover:text-gray-600 dark:hover:text-gray-300"
                title="Copy full trace ID"
              >
                <svg className="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" strokeWidth="1.5" stroke="currentColor">
                  <path strokeLinecap="round" strokeLinejoin="round" d="M15.666 3.888A2.25 2.25 0 0 0 13.5 2.25h-3c-1.03 0-1.9.693-2.166 1.638m7.332 0c.055.194.084.4.084.612v0a.75.75 0 0 1-.75.75H9.75a.75.75 0 0 1-.75-.75v0c0-.212.03-.418.084-.612m7.332 0c.646.049 1.288.11 1.927.184 1.1.128 1.907 1.077 1.907 2.185V19.5a2.25 2.25 0 0 1-2.25 2.25H6.75A2.25 2.25 0 0 1 4.5 19.5V6.257c0-1.108.806-2.057 1.907-2.185a48.208 48.208 0 0 1 1.927-.184" />
                </svg>
              </button>
            </span>
          );
        },
      },
      {
        header: "Job ID",
        accessorKey: "job_id",
      },
      {
        header: "Status",
        accessorKey: "status",
        cell: ({ getValue }) => <StatusBadge status={getValue()} />,
      },
      {
        header: "Attempt",
        accessorKey: "attempt",
      },
      {
        header: "Result",
        accessorKey: "result",
        cell: ({ getValue }) => <ResultCell value={getValue()} />,
      },
      {
        header: "Started At",
        accessorKey: "started_at",
        cell: ({ getValue }) =>
          getValue()
            ? new Date(getValue()).toLocaleString()
            : "-",
      },
      {
        header: "Finished At",
        accessorKey: "finished_at",
        cell: ({ getValue }) =>
          getValue()
            ? new Date(getValue()).toLocaleString()
            : "-",
      },
      ...(showTimeline
        ? [
            {
              id: "timeline",
              header: "Timeline",
              cell: ({ row }) => {
                const id = row.original.execution_id;
                const open = openId === id;
                return (
                  <button
                    type="button"
                    onClick={() => setOpenId(open ? null : id)}
                    aria-expanded={open}
                    aria-label={`${open ? "Hide" : "Show"} timeline for ${id}`}
                    className="text-xs font-medium text-blue-600 dark:text-blue-400 hover:underline"
                  >
                    {open ? "Hide" : "Timeline"}
                  </button>
                );
              },
            },
          ]
        : []),
    ],
    [showTimeline, openId]
  );

  const table = useReactTable({
    data: executions ?? [],
    columns,
    getCoreRowModel: getCoreRowModel(),
  });

  return (
    <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 overflow-x-auto">
      <table className="w-full">
        <thead className="bg-gray-50 dark:bg-gray-800/50">
          {table.getHeaderGroups().map(hg => (
            <tr key={hg.id}>
              {hg.headers.map(header => (
                <th
                  key={header.id}
                  className="px-4 py-3 text-left text-sm font-semibold text-gray-700 dark:text-gray-300"
                >
                  {flexRender(
                    header.column.columnDef.header,
                    header.getContext()
                  )}
                </th>
              ))}
            </tr>
          ))}
        </thead>

        <tbody>
          {table.getRowModel().rows.map(row => (
            <React.Fragment key={row.id}>
            <tr className="border-t border-gray-100 dark:border-gray-800 hover:bg-gray-50 dark:hover:bg-gray-800/50">
              {row.getVisibleCells().map(cell => (
                <td key={cell.id} className="px-4 py-3 text-sm text-gray-700 dark:text-gray-300">
                  {flexRender(
                    cell.column.columnDef.cell ??
                      cell.column.columnDef.accessorKey,
                    cell.getContext()
                  )}
                </td>
              ))}
            </tr>
            {showTimeline && openId === row.original.execution_id && (
              <tr className="bg-gray-50 dark:bg-gray-800/40">
                <td colSpan={columns.length} className="px-4 pb-4 pt-1">
                  <EventTimeline executionId={openId} />
                </td>
              </tr>
            )}
            </React.Fragment>
          ))}

          {executions?.length === 0 && (
            <tr>
              <td
                colSpan={columns.length}
                className="text-center py-12 text-gray-500 dark:text-gray-400"
              >
                <svg className="mx-auto h-10 w-10 text-gray-300 dark:text-gray-600 mb-3" fill="none" viewBox="0 0 24 24" strokeWidth="1.5" stroke="currentColor">
                  <path strokeLinecap="round" strokeLinejoin="round" d="M5.25 5.653c0-.856.917-1.398 1.667-.986l11.54 6.347a1.125 1.125 0 0 1 0 1.972l-11.54 6.347a1.125 1.125 0 0 1-1.667-.986V5.653Z" />
                </svg>
                <p className="font-medium">No executions found</p>
                <p className="text-sm mt-1">Executions will appear here once jobs start running.</p>
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
