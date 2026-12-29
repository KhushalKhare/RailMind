import { useState } from "react";
import type { RailMindApi, RunOut } from "../api/types";
import { approvalControls } from "../approval";
import { validateApproval } from "../validation";
import { ErrorBox } from "./ErrorBox";

const NOTE = "Decision recorded only. No railway operation was executed.";
const hhmm = (iso: string) => iso.replace("T", " ").slice(0, 16);

export function ApprovalPanel({ api, run, onDecided }: { api: RailMindApi; run: RunOut; onDecided: () => void }) {
  const ctl = approvalControls(run);
  const [operator, setOperator] = useState("");
  const [comment, setComment] = useState("");
  const [formError, setFormError] = useState<string | null>(null);
  const [apiError, setApiError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const decide = async (kind: "approve" | "reject") => {
    setApiError(null);
    const { error, value } = validateApproval(operator, comment);
    setFormError(error);
    if (!value) return;
    setBusy(true);
    try {
      if (kind === "approve") await api.approveRun(run.id, value);
      else await api.rejectRun(run.id, value);
      setComment("");
      onDecided();
    } catch (e) {
      setApiError(e);
    } finally {
      setBusy(false);
    }
  };

  const last = run.decisions[run.decisions.length - 1];
  return (
    <section className="card decision" aria-label="Human decision">
      <h3>Decision <span className="muted small" data-testid="approval-state">{run.approval_state.replace("_", " ")}</span></h3>
      {last && (
        <p className={last.decision === "approved" ? "verified" : "rejected"}>
          {last.decision === "approved" ? "✓ Approved" : "✗ Rejected"} by {last.operator} at {hhmm(last.decided_at)} UTC
          {last.comment ? ` — “${last.comment}”` : ""}
        </p>
      )}
      {ctl.show && (
        <>
          <div className="decision-form">
            <input aria-label="Operator id" placeholder="Operator id" value={operator}
              onChange={(e) => setOperator(e.target.value)} maxLength={80} />
            <input aria-label="Comment" placeholder="Comment (optional)" value={comment}
              onChange={(e) => setComment(e.target.value)} maxLength={500} />
            {ctl.canApprove && (
              <button type="button" className="approve" aria-label="Approve recommendation" disabled={busy}
                onClick={() => decide("approve")}>Approve</button>
            )}
            {ctl.canReject && (
              <button type="button" className="reject" aria-label="Reject recommendation" disabled={busy}
                onClick={() => decide("reject")}>Reject</button>
            )}
          </div>
          {formError && <p className="field-error" role="alert">{formError}</p>}
          <ErrorBox error={apiError} title="Decision not recorded" />
        </>
      )}
      {!ctl.show && run.approval_state === "not_applicable" && <p className="muted small">No decision needed.</p>}
      <p className="muted small">{NOTE}</p>
      {run.decisions.length > 0 && (
        <table className="table audit" aria-label="Audit history">
          <thead><tr><th>Time (UTC)</th><th>Decision</th><th>Operator</th></tr></thead>
          <tbody>
            {run.decisions.map((d) => (
              <tr key={d.id}><td>{hhmm(d.decided_at)}</td><td>{d.decision}</td><td>{d.operator}</td></tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
