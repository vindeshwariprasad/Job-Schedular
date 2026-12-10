import { api } from "./auth";
import { cursorParams } from "./pagination";

// Cursor-paginated: pass next_cursor / prev_cursor from the previous response.
export const getJobs = (page = {}) =>
  api.get("/jobs", { params: cursorParams(page) }).then(res => res.data);

// Server-side name search for pickers: returns at most `size` active jobs.
// Scales to any number of jobs (the old picker loaded them all at once).
export const searchJobs = (q, size = 20, signal) => {
  const params = { size, is_active: true };
  if (q) params.q = q;
  return api.get("/jobs", { params, signal }).then(res => res.data);
};

export const createJob = (data) =>
  api.post("/jobs", data).then(res => res.data);

export const getJob = (id) =>
  api.get(`/jobs/${id}`).then(res => res.data);

export const getJobDependents = (id) =>
  api.get(`/jobs/${id}/dependents`).then(res => res.data);

export const deleteJob = (id, cascade = false) =>
  api.delete(`/jobs/${id}`, { params: { cascade } }).then(res => res.data);
