import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import {
  createSchedule,
  getSchedule,
  pauseSchedule,
  resumeSchedule,
  deleteSchedule,
  previewSchedule,
} from "../api/schedules";
import { getApiErrorMessage } from "../utils/apiError";

export const useSchedule = (jobId) =>
  useQuery({
    queryKey: ["schedule", jobId],
    queryFn: () => getSchedule(jobId),
    enabled: !!jobId,
    retry: false,
  });

/**
 * Validate a cron expression on the server and fetch its next run times.
 *
 * The expression is part of the query key, so a slow response for an older
 * expression can never overwrite the result for the current one, and React
 * Query aborts the superseded request via `signal`. Pass an already-debounced
 * value to avoid a request per keystroke.
 */
export const useSchedulePreview = (cronExpression, count = 5) =>
  useQuery({
    queryKey: ["schedule-preview", cronExpression, count],
    queryFn: ({ signal }) => previewSchedule(cronExpression, count, signal),
    enabled: !!cronExpression,
    retry: false,
    staleTime: 30_000,
  });

export const useCreateSchedule = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ jobId, cron_expression, max_runs }) =>
      createSchedule(jobId, { cron_expression, max_runs: max_runs || null }),
    onSuccess: (_data, variables) => {
      toast.success("Schedule created successfully!");
      queryClient.invalidateQueries({ queryKey: ["schedule", variables.jobId] });
    },
    onError: (err) => {
      toast.error(getApiErrorMessage(err, "Failed to create schedule"));
    },
  });
};

export const usePauseSchedule = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId) => pauseSchedule(jobId),
    onSuccess: (_data, jobId) => {
      toast.success("Schedule paused");
      queryClient.invalidateQueries({ queryKey: ["schedule", jobId] });
    },
    onError: (err) => {
      toast.error(getApiErrorMessage(err, "Failed to pause schedule"));
    },
  });
};

export const useResumeSchedule = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId) => resumeSchedule(jobId),
    onSuccess: (_data, jobId) => {
      toast.success("Schedule resumed");
      queryClient.invalidateQueries({ queryKey: ["schedule", jobId] });
    },
    onError: (err) => {
      toast.error(getApiErrorMessage(err, "Failed to resume schedule"));
    },
  });
};

export const useDeleteSchedule = () => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId) => deleteSchedule(jobId),
    onSuccess: (_data, jobId) => {
      toast.success("Schedule deleted");
      queryClient.setQueryData(["schedule", jobId], null);
    },
    onError: (err) => {
      toast.error(getApiErrorMessage(err, "Failed to delete schedule"));
    },
  });
};
