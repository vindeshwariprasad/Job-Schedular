import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { getDLQ } from "../api/dlq";
import DLQTable from "../components/DLQTable";
import CursorPagination from "../components/CursorPagination";
import { useCursorPagination } from "../hooks/useCursorPagination";
import { useUserStats } from "../hooks/useUserStats";

const PAGE_SIZE = 20;

function SkeletonStats() {
  return (
    <div className="grid grid-cols-3 gap-4">
      {[1, 2, 3].map((i) => (
        <div key={i} className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4 animate-pulse">
          <div className="h-3 bg-gray-200 dark:bg-gray-700 rounded w-20 mb-3" />
          <div className="h-7 bg-gray-200 dark:bg-gray-700 rounded w-12" />
        </div>
      ))}
    </div>
  );
}

function SkeletonTable() {
  return (
    <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-6 animate-pulse space-y-4">
      {[1, 2, 3].map((i) => (
        <div key={i} className="flex gap-4">
          <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded w-20" />
          <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded w-12" />
          <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded flex-1" />
          <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded w-32" />
          <div className="h-4 bg-gray-200 dark:bg-gray-700 rounded w-16" />
        </div>
      ))}
    </div>
  );
}

export default function DLQ() {
  const pagination = useCursorPagination();
  const { cursor, direction } = pagination;

  const { data, isLoading, isFetching } = useQuery({
    queryKey: ["dlq", cursor, direction],
    queryFn: () => getDLQ({ cursor, direction, size: PAGE_SIZE }),
    refetchInterval: 10000,
    placeholderData: keepPreviousData,
  });
  // The list no longer returns a total (counting every row on each page load
  // is what cursor pagination avoids); the DLQ total comes from user-stats.
  const { data: userStats } = useUserStats();

  const entries = data?.items || [];
  // All three stats describe the whole DLQ (from user-stats), not the page on
  // screen; previously "Jobs Affected" and "Latest Failure" were computed from
  // the current page of 20 entries only.
  const totalFailed = userStats?.dlq ?? "—";
  const uniqueJobs = userStats?.dlq_jobs_affected ?? "—";
  // "—" while stats load; "None" (rendered below) only when the DLQ is empty.
  let mostRecent = "—";
  if (userStats) {
    mostRecent = userStats.dlq_latest_failure
      ? new Date(userStats.dlq_latest_failure).toLocaleString()
      : null;
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">Dead Letter Queue</h1>
        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Failed executions that exceeded retry limits. Replay is manual to
          prevent cascading failures.
        </p>
      </div>

      {/* Stats */}
      {isLoading ? (
        <SkeletonStats />
      ) : (
        <div className="grid grid-cols-3 gap-4">
          <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
            <p className="text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wide">
              Total Failed
            </p>
            <p className="mt-1 text-2xl font-bold text-red-600">
              {totalFailed}
            </p>
          </div>
          <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
            <p className="text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wide">
              Jobs Affected
            </p>
            <p className="mt-1 text-2xl font-bold text-gray-900 dark:text-white">
              {uniqueJobs}
            </p>
          </div>
          <div className="bg-white dark:bg-gray-900 rounded-xl shadow border border-gray-100 dark:border-gray-800 p-4">
            <p className="text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wide">
              Latest Failure
            </p>
            <p className="mt-1 text-sm font-semibold text-gray-900 dark:text-white">
              {mostRecent || "None"}
            </p>
          </div>
        </div>
      )}

      {/* Table */}
      {isLoading ? (
        <SkeletonTable />
      ) : (
        <>
          <DLQTable entries={entries} />
          <CursorPagination page={data} pagination={pagination} isFetching={isFetching} />
        </>
      )}
    </div>
  );
}
