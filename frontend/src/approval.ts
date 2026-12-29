import type { RunOut } from "./api/types";

/** Approval controls derived from the contract's state machine. */
export function approvalControls(run: Pick<RunOut, "status" | "final_status" | "approval_state">) {
  const pending = run.status === "completed" && run.approval_state === "pending";
  return {
    show: pending,
    canApprove: pending && run.final_status === "RECOMMENDED",
    canReject: pending && (run.final_status === "RECOMMENDED" || run.final_status === "ESCALATED_HUMAN_REVIEW"),
  };
}
