import { useState } from "react";

const firstPage = (key) => ({ key, cursor: null, direction: "next", pageNumber: 1 });

/**
 * Navigation state for a cursor-paginated list.
 *
 * Cursor APIs can't jump to "page 7"; they move one page at a time using
 * the next_cursor / prev_cursor returned with each page. This hook keeps the
 * cursor to request plus a page counter for display.
 *
 * `resetKey`: when it changes (e.g. a status filter), navigation restarts
 * from the first page, because a cursor's position only makes sense for
 * the filter it was produced under.
 */
export function useCursorPagination(resetKey = null) {
  const [state, setState] = useState(() => firstPage(resetKey));

  // Reset during render when the filter changes (React's recommended pattern
  // for state derived from props), so the stale cursor is never requested.
  let current = state;
  if (state.key !== resetKey) {
    current = firstPage(resetKey);
    setState(current);
  }

  return {
    cursor: current.cursor,
    direction: current.direction,
    pageNumber: current.pageNumber,
    goNext: (nextCursor) => {
      if (!nextCursor) return;
      setState((s) => ({ ...s, cursor: nextCursor, direction: "next", pageNumber: s.pageNumber + 1 }));
    },
    goPrev: (prevCursor) => {
      setState((s) =>
        prevCursor
          ? { ...s, cursor: prevCursor, direction: "prev", pageNumber: Math.max(1, s.pageNumber - 1) }
          : firstPage(s.key),
      );
    },
    reset: () => setState((s) => firstPage(s.key)),
  };
}
