import type { RunResultOut, StrategyOut } from "../api/types";

const fmt = (v: unknown, digits = 1): string => {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "number") return Number.isInteger(v) ? String(v) : v.toFixed(digits);
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
};

type Leg = NonNullable<RunResultOut["recommendation"]>["journey"]["legs"][number];
interface StripRow { time: string; station: string | null; line: string | null; change: boolean }

/** The journey as a printed-timetable extract: aligned times, a stop line, the line at each boarding. */
export function stripRows(legs: Leg[]): StripRow[] {
  const rows: StripRow[] = [];
  legs.forEach((l, i) => {
    const prevTo = i > 0 ? legs[i - 1].to : null;
    // boarding row; at a change station the name is already on the arrival row above
    rows.push({ time: fmt(l.dep), station: prevTo && prevTo === l.from ? null : fmt(l.from), line: l.line ? String(l.line) : null, change: false });
    rows.push({ time: fmt(l.arr), station: fmt(l.to), line: null, change: i < legs.length - 1 });
  });
  return rows;
}

function TimetableStrip({ legs }: { legs: Leg[] }) {
  return (
    <ol className="strip" aria-label="Journey">
      {stripRows(legs).map((r, i) => (
        <li key={i} className={r.station === null ? "board" : ""}>
          <span className="t">{r.time}</span>
          <span className="node" aria-hidden="true" />
          <span className="st">{r.station}{r.change && <span className="muted"> · change</span>}</span>
          <span>{r.line && <span className="badge-line">{r.line}</span>}</span>
        </li>
      ))}
    </ol>
  );
}

/** The main result: what to do, when the passenger now departs and arrives, and whether it was verified. */
export function RecommendationPanel({ rec }: { rec: RunResultOut["recommendation"] }) {
  if (!rec) return null;
  const v = rec.verification;
  const verified = v.verdict === "PASS";
  return (
    <section className="card result" aria-label="Recommendation">
      <p className="kicker">Recommendation</p>
      <h2>Strategy {rec.strategy} · {rec.name}</h2>
      <p className="times">
        <span><small>Depart</small>{rec.journey.departure}</span>
        <span className="arrow">→</span>
        <span><small>Arrive</small>{rec.journey.arrival}</span>
      </p>
      {rec.journey.legs.length > 0 && <TimetableStrip legs={rec.journey.legs} />}
      <p className={verified ? "verified" : "not-verified"}>
        {verified ? `Verified ✓ (${v.checks_passed}/${v.checks_total} checks)` : `Not verified (${v.checks_passed}/${v.checks_total} checks)`}
      </p>
      {rec.passenger_hours_saved_vs_A !== null && rec.passenger_hours_saved_vs_A !== undefined && (
        <p className="muted small">
          ≈ <span data-testid="ph-saved">{fmt(rec.passenger_hours_saved_vs_A)}</span> passenger-hours saved vs. no action
          (simulated with synthetic passenger numbers, not real savings)
        </p>
      )}
    </section>
  );
}

export function StrategyTable({ strategies, recommended }: { strategies: StrategyOut[]; recommended: string | null }) {
  if (strategies.length === 0) return null;
  return (
    <section aria-label="Strategy comparison">
      <h4>Strategies compared</h4>
      <table className="table">
        <thead><tr><th>Strategy</th><th>Applicable</th><th>Passenger-hours</th><th>Saved vs A</th></tr></thead>
        <tbody>
          {strategies.map((s) => (
            <tr key={s.strategy} className={s.strategy === recommended ? "chosen" : s.applicable ? "" : "muted"}>
              <td>{s.strategy} · {s.name}{s.strategy === recommended ? " ✓" : ""}</td>
              <td>{s.applicable ? "yes" : <span title={s.reason ?? undefined}>no{s.reason ? ` (${s.reason})` : ""}</span>}</td>
              <td>{fmt(s.total_passenger_hours)}</td>
              <td>{fmt(s.improvement_vs_A_passenger_hours)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="muted small">Simulated outcomes with synthetic passenger numbers.</p>
    </section>
  );
}

/** Columns are taken from the keys present in the items (the tool's shape is not fixed by the contract). */
export function AffectedTable({ data }: { data: RunResultOut["affected_connections"] }) {
  if (!data) return null;
  const items = Array.isArray(data.items) ? data.items : [];
  const cols: string[] = [];
  for (const it of items) for (const k of Object.keys(it ?? {})) if (!cols.includes(k)) cols.push(k);
  return (
    <section aria-label="Affected connections">
      <h4>Affected connections · {fmt(data.missed_connections_count)} missed</h4>
      {items.length === 0 ? <p className="muted small">None reported.</p> : (
        <div className="scroll-x">
          <table className="table">
            <thead><tr>{cols.map((c) => <th key={c}>{c.replace(/_/g, " ")}</th>)}</tr></thead>
            <tbody>
              {items.map((it, i) => (
                <tr key={i}>{cols.map((c) => <td key={c}>{fmt((it ?? {})[c])}</td>)}</tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

export function VerificationPanel({ ver }: { ver: RunResultOut["verification"] }) {
  if (!ver) return null;
  return (
    <section aria-label="Independent verification">
      <h4>Independent verification: {ver.verdict}</h4>
      {ver.checks.length === 0 ? <p className="muted small">No checks reported.</p> : (
        <ul className="checks">
          {ver.checks.map((c, i) => (
            <li key={i} className={c.verdict === "PASS" ? "" : "check-bad"}>
              {c.verdict === "PASS" ? "✓" : "✗"} <span className="mono">{c.check}</span>
              {c.detail && <span className="muted"> {c.detail}</span>}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
