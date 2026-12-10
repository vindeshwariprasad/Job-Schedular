const buttonClass =
  "px-3 py-1.5 text-sm font-medium rounded-lg border border-gray-300 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 disabled:opacity-40 disabled:cursor-not-allowed transition-colors";

/**
 * Prev / Next controls for a cursor-paginated list.
 *
 * Props:
 *  - page: the API response ({ items, next_cursor, prev_cursor, has_more })
 *  - pagination: the object returned by useCursorPagination()
 *  - isFetching: disables the buttons while a page is loading
 */
export default function CursorPagination({ page, pagination, isFetching = false }) {
  if (!page) return null;

  const hasPrev = Boolean(page.prev_cursor);
  const hasNext = Boolean(page.next_cursor);
  const count = page.items?.length ?? 0;
  // At the top of the list the counter is 1, even if rows were deleted while
  // navigating (which can make a locally counted page number drift).
  const pageNumber = hasPrev ? pagination.pageNumber : 1;
  const navigatedAway = pagination.cursor !== null;

  // Nothing to page through.
  if (!hasPrev && !hasNext && !navigatedAway) return null;

  // Landed on an empty page (e.g. its rows were deleted meanwhile).
  if (count === 0 && navigatedAway) {
    return (
      <div className="flex items-center justify-between px-4 py-3">
        <p className="text-sm text-gray-500 dark:text-gray-400">No more items here.</p>
        <button onClick={pagination.reset} className={buttonClass}>
          Back to first page
        </button>
      </div>
    );
  }

  return (
    <nav aria-label="Pagination" className="flex items-center justify-between px-4 py-3">
      <p className="text-sm text-gray-500 dark:text-gray-400" aria-live="polite">
        Page {pageNumber} · showing {count} item{count === 1 ? "" : "s"}
      </p>

      <div className="flex gap-2">
        {pageNumber > 2 && (
          <button onClick={pagination.reset} disabled={isFetching} className={buttonClass}>
            First
          </button>
        )}
        <button
          onClick={() => pagination.goPrev(page.prev_cursor)}
          disabled={!hasPrev || isFetching}
          className={buttonClass}
        >
          Previous
        </button>
        <button
          onClick={() => pagination.goNext(page.next_cursor)}
          disabled={!hasNext || isFetching}
          className={buttonClass}
        >
          Next
        </button>
      </div>
    </nav>
  );
}
