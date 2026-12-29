import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { ApprovalState, FinalStatus, RailMindApi } from "../api/types";
import { approvalControls } from "../approval";
import { ApprovalPanel } from "../components/ApprovalPanel";
import { makeRun } from "./fixtures";

const api = (over: Partial<RailMindApi> = {}) => ({ mode: "real", approveRun: vi.fn(), rejectRun: vi.fn(), ...over }) as unknown as RailMindApi;

describe("approvalControls (state machine)", () => {
  const cases: [FinalStatus, ApprovalState, boolean, boolean, boolean][] = [
    ["RECOMMENDED", "pending", true, true, true],
    ["ESCALATED_HUMAN_REVIEW", "pending", true, false, true],
    ["RECOMMENDED", "approved", false, false, false],
    ["RECOMMENDED", "rejected", false, false, false],
    ["ESCALATED_HUMAN_REVIEW", "rejected", false, false, false],
    ["NEEDS_CLARIFICATION", "not_applicable", false, false, false],
    ["ERROR", "not_applicable", false, false, false],
  ];
  it.each(cases)("%s / %s", (fs, st, show, approve, reject) => {
    expect(approvalControls(makeRun({ final_status: fs, approval_state: st }))).toEqual({ show, canApprove: approve, canReject: reject });
  });
  it("hides controls while the run is not completed", () => {
    expect(approvalControls(makeRun({ status: "running", approval_state: "pending" })).show).toBe(false);
  });
});

describe("ApprovalPanel", () => {
  it("shows approve and reject for a pending RECOMMENDED run, with the decision-only note", () => {
    render(<ApprovalPanel api={api()} run={makeRun()} onDecided={() => {}} />);
    expect(screen.getByRole("button", { name: /approve recommendation/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /reject recommendation/i })).toBeInTheDocument();
    expect(screen.getByText(/Decision recorded only\. No railway operation was executed\./)).toBeInTheDocument();
  });

  it("hides approve for ESCALATED_HUMAN_REVIEW but allows reject", () => {
    render(<ApprovalPanel api={api()} run={makeRun({ final_status: "ESCALATED_HUMAN_REVIEW" })} onDecided={() => {}} />);
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
    expect(screen.getByRole("button", { name: /reject/i })).toBeInTheDocument();
  });

  it.each(["approved", "rejected", "not_applicable"] as const)("shows no controls when approval_state is %s", (st) => {
    render(<ApprovalPanel api={api()} run={makeRun({ approval_state: st })} onDecided={() => {}} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByTestId("approval-state")).toHaveTextContent(st.replace("_", " "));
  });

  it("requires an operator id and sends the decision", async () => {
    const approveRun = vi.fn(async () => ({}));
    const onDecided = vi.fn();
    render(<ApprovalPanel api={api({ approveRun } as never)} run={makeRun()} onDecided={onDecided} />);
    fireEvent.click(screen.getByRole("button", { name: /approve recommendation/i }));
    expect(await screen.findByText(/Operator id is required/)).toBeInTheDocument();
    expect(approveRun).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Operator id"), { target: { value: "dispatcher-1" } });
    fireEvent.change(screen.getByLabelText("Comment"), { target: { value: "looks good" } });
    fireEvent.click(screen.getByRole("button", { name: /approve recommendation/i }));
    await waitFor(() => expect(onDecided).toHaveBeenCalled());
    expect(approveRun).toHaveBeenCalledWith("run-1", { operator: "dispatcher-1", comment: "looks good" });
  });

  it("shows the error envelope code on a 409", async () => {
    const rejectRun = vi.fn(async () => { throw new ApiError(409, "INVALID_STATE_TRANSITION", "already decided", "req-9"); });
    render(<ApprovalPanel api={api({ rejectRun } as never)} run={makeRun()} onDecided={() => {}} />);
    fireEvent.change(screen.getByLabelText("Operator id"), { target: { value: "op" } });
    fireEvent.click(screen.getByRole("button", { name: /reject/i }));
    expect(await screen.findByTestId("error-code")).toHaveTextContent("INVALID_STATE_TRANSITION");
    expect(screen.getByText(/already decided/)).toBeInTheDocument();
  });

  it("renders the audit history", () => {
    const run = makeRun({ approval_state: "approved", decisions: [{
      id: "d1", run_id: "run-1", decision: "approved", operator: "dispatcher-1", comment: null,
      recommendation_sha256: "a".repeat(64), decided_at: "2026-12-29T15:05:00Z",
      note: "Decision recorded only. No railway operation was executed." }] });
    render(<ApprovalPanel api={api()} run={run} onDecided={() => {}} />);
    const table = screen.getByRole("table", { name: /audit history/i });
    expect(table).toHaveTextContent("dispatcher-1");
    expect(table).toHaveTextContent("approved");
  });
});
