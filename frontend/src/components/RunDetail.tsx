import { useEffect, useMemo, useRef } from "react";
import type { DisruptionOut, RailMindApi, RunOut } from "../api/types";
import { useRunPolling } from "../useRunPolling";
import { ApprovalPanel } from "./ApprovalPanel";
import { StatusPill } from "./Badges";
import { ClarificationForm } from "./ClarificationForm";
import { ErrorBox } from "./ErrorBox";
import { AffectedTable, RecommendationPanel, StrategyTable, VerificationPanel } from "./ResultTables";
import { RouteMap } from "./RouteMap";

export function RunDetail({ api, disruption, onRunChanged }: {
  api: RailMindApi; disruption: DisruptionOut; onRunChanged?: (run: RunOut) => void;
}) {
  const { run, result, error, polling, refresh } = useRunPolling(api, disruption.run_id);
  const lastKey = useRef<string>("");
  useEffect(() => {
    if (!run || !onRunChanged) return;
    const key = `${run.status}|${run.final_status}|${run.approval_state}|${run.attempt}`;
    if (key !== lastKey.current) {
      lastKey.current = key;
      onRunChanged(run);
    }
  }, [run, onRunChanged]);

  const ev = disruption.event;
  const done = run?.status === "completed";
  const final = run?.final_status;
  const analysed = done ? result?.disruption : null;
  // stations where the recommended journey changes train: labelled on the map
  const legs = result?.recommendation?.journey.legs;
  const changeStations = useMemo(() => (legs ?? []).slice(1).map((l) => String(l.from ?? "")).filter(Boolean), [legs]);
  return (
    <div className="run-detail">
      <header className="run-head">
        <h2>
          {ev.line ? `${ev.line} ` : ""}{ev.origin} {ev.departure_time} → {ev.destination}
          <span className="muted"> · {ev.kind === "delay" ? `+${ev.delay_min} min` : "cancelled"} · {ev.service_date}</span>
        </h2>
        {run && <StatusPill status={run.status} finalStatus={run.final_status} />}
      </header>

      {!run && !error && <p className="muted" role="status">Loading…</p>}
      {polling && run && <p className="muted" role="status">Analysing the disruption…</p>}
      <ErrorBox error={error} title="Could not load the run" />
      {run?.status === "failed" && (
        <div className="error-box" role="alert">The analysis failed{run.error ? `: ${run.error.message}` : "."}</div>
      )}
      {final === "ESCALATED_HUMAN_REVIEW" && (
        <div className="callout" role="alert">
          <strong>Needs human review.</strong> No verified feasible option was found.{result?.message ? ` ${result.message}` : ""}
        </div>
      )}
      {done && final && !["RECOMMENDED", "ESCALATED_HUMAN_REVIEW", "NEEDS_CLARIFICATION"].includes(final) && (
        <div className="error-box" role="alert">No recommendation{result?.message ? `: ${result.message}` : "."}</div>
      )}
      {final === "NEEDS_CLARIFICATION" && result?.clarification && done && (
        <ClarificationForm api={api} runId={run!.id} question={result.clarification.question} onResumed={refresh} />
      )}

      {analysed && (
        <p className="muted" data-testid="analysed">
          Analysed: {analysed.line ?? "train"} from {analysed.from_station ?? "unknown station"} at {analysed.scheduled_departure ?? "unknown time"},
          {" "}{analysed.kind === "delay" ? `+${analysed.delay_min} min` : "cancelled"}
        </p>
      )}

      {result && done && <>
        <RecommendationPanel rec={result.recommendation} />
        <RouteMap routes={result.routes} changeStations={changeStations} />
      </>}

      {run && done && <ApprovalPanel api={api} run={run} onDecided={refresh} />}

      {result && done && (result.strategies.length > 0 || result.verification || result.affected_connections) && (
        <details className="card details">
          <summary>Details</summary>
          <StrategyTable strategies={result.strategies} recommended={result.recommendation?.strategy ?? null} />
          <AffectedTable data={result.affected_connections} />
          <VerificationPanel ver={result.verification} />
        </details>
      )}
    </div>
  );
}
