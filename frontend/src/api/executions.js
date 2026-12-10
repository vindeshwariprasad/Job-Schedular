import { api } from "./auth";
import { cursorParams } from "./pagination";

// Cursor-paginated: pass next_cursor / prev_cursor from the previous response.
export const getExecutions = (status, page = {}) => {
  const params = cursorParams(page);
  if (status) params.status = status;
  return api
    .get("/admin/dlq/executions", { params })
    .then(res => res.data);
};
