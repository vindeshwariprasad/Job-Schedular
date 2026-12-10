// Query params for cursor-paginated list endpoints.
// Only sends cursor/direction when navigating; the first page needs neither.
export function cursorParams({ cursor = null, direction = "next", size = 20 } = {}) {
  const params = { size };
  if (cursor) {
    params.cursor = cursor;
    params.direction = direction;
  }
  return params;
}
