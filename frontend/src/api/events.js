import { api } from "./auth";

export const getExecutionEvents = (executionId) =>
  api
    .get(`/admin/dlq/executions/${executionId}/events`)
    .then((res) => res.data);
