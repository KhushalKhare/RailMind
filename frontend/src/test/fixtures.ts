import type { ApprovalState, FinalStatus, RunOut, RunStatus } from "../api/types";

export function makeRun(over: Partial<RunOut> & { status?: RunStatus; final_status?: FinalStatus | null;
  approval_state?: ApprovalState } = {}): RunOut {
  return {
    id: "run-1", disruption_id: "dis-1", thread_id: "thr_1", status: "completed", final_status: "RECOMMENDED",
    approval_state: "pending", llm_mode: "mock", trace_id: null, attempt: 1, metrics: null, error: null,
    decisions: [], created_at: "2026-12-29T15:00:00Z", started_at: null, finished_at: null, ...over,
  };
}
