import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "./api/client";
import type { RailMindApi, RunOut, RunResultOut } from "./api/types";
import { ACTIVE_RUN_STATUSES } from "./api/types";
import { POLL_INTERVAL_MS } from "./config";

export interface RunPollState {
  run: RunOut | null;
  result: RunResultOut | null;
  error: ApiError | null;
  polling: boolean;
}

const asApiError = (e: unknown) =>
  e instanceof ApiError ? e : new ApiError(0, "CLIENT_ERROR", "Unexpected client error.");

/** The API may answer again soon: network errors and 5xx. A 4xx will not change by asking again. */
const isTransient = (e: ApiError) => e.status === 0 || e.status >= 500;
const MAX_RETRY_MS = 15_000;

/**
 * Polls GET /runs/{id} every `intervalMs` while the run is queued or running (contract: 2 s), then
 * loads GET /runs/{id}/result once it is completed. After a transient error it shows the error and keeps
 * polling with a growing delay (BUG-020). `refresh()` restarts polling (after resume/decision).
 */
export function useRunPolling(api: RailMindApi, runId: string | null, intervalMs = POLL_INTERVAL_MS) {
  const [state, setState] = useState<RunPollState>({ run: null, result: null, error: null, polling: false });
  const [generation, setGeneration] = useState(0);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!runId) {
      setState({ run: null, result: null, error: null, polling: false });
      return;
    }
    let cancelled = false;
    let failures = 0;
    const retryLater = () => {
      timer.current = setTimeout(tick, Math.min(intervalMs * 2 ** failures++, MAX_RETRY_MS));
    };
    const tick = async () => {
      try {
        const run = await api.getRun(runId);
        if (cancelled) return;
        if (ACTIVE_RUN_STATUSES.includes(run.status)) {
          failures = 0;
          setState((s) => ({ ...s, run, result: null, error: null, polling: true }));
          timer.current = setTimeout(tick, intervalMs);
          return;
        }
        let result: RunResultOut | null = null;
        let error: ApiError | null = null;
        if (run.status === "completed") {
          try {
            result = await api.getRunResult(runId);
          } catch (e) {
            error = asApiError(e);
          }
        }
        if (cancelled) return;
        const again = error !== null && isTransient(error);
        setState({ run, result, error, polling: again });
        if (again) retryLater();
      } catch (e) {
        if (cancelled) return;
        const error = asApiError(e);
        const again = isTransient(error);
        setState((s) => ({ ...s, error, polling: again }));
        if (again) retryLater();
      }
    };
    setState((s) => (s.run?.id === runId ? { ...s, polling: true } : { run: null, result: null, error: null, polling: true }));
    void tick();
    return () => {
      cancelled = true;
      if (timer.current) clearTimeout(timer.current);
      timer.current = null;
    };
  }, [api, runId, intervalMs, generation]);

  const refresh = useCallback(() => setGeneration((g) => g + 1), []);
  return { ...state, refresh };
}
