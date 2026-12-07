import { useQuery } from "@tanstack/react-query";
import { getExecutionEvents } from "../api/events";

export const useEventTimeline = (executionId) =>
  useQuery({
    queryKey: ["execution-events", executionId],
    queryFn: () => getExecutionEvents(executionId),
    enabled: !!executionId,
  });
