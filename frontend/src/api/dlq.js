import { api } from "./auth";
import { cursorParams } from "./pagination";

// Cursor-paginated: pass next_cursor / prev_cursor from the previous response.
// The total DLQ count comes from /admin/dlq/user-stats (see useUserStats).
export const getDLQ = (page = {}) =>
  api.get("/admin/dlq", { params: cursorParams(page) }).then(res => res.data);

export const replayDLQ = (executionId) =>
  api.post(`/admin/dlq/${executionId}/replay`)
       .then(res => res.data);
