import { useState } from "react";
import type { RailMindApi } from "../api/types";
import { validateAnswer } from "../validation";
import { ErrorBox } from "./ErrorBox";

export function ClarificationForm({ api, runId, question, onResumed }: {
  api: RailMindApi; runId: string; question: string; onResumed: () => void;
}) {
  const [answer, setAnswer] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [apiError, setApiError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setApiError(null);
    const v = validateAnswer(answer);
    setErr(v);
    if (v) return;
    setBusy(true);
    try {
      await api.resumeRun(runId, { answer: answer.trim() });
      setAnswer("");
      onResumed();
    } catch (ex) {
      setApiError(ex);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="card" onSubmit={submit} noValidate aria-label="Clarification">
      <h3>Clarification needed</h3>
      <p className="question">{question}</p>
      <label className="field">
        <span>Answer</span>
        <textarea aria-label="Answer" value={answer} onChange={(e) => setAnswer(e.target.value)} rows={2} />
      </label>
      {err && <p className="field-error" role="alert">{err}</p>}
      <button type="submit" disabled={busy}>{busy ? "Resuming…" : "Resume run"}</button>
      <ErrorBox error={apiError} title="Resume failed" />
    </form>
  );
}
