import type { FinalStatus } from "../api/types";

type Tone = "busy" | "ok" | "warn" | "bad";

/** One small status pill: maps run/disruption status (+ final status) to a plain-language label. */
export function statusLabel(status: string, finalStatus?: FinalStatus | null): { label: string; tone: Tone } {
  if (status === "failed") return { label: "Failed", tone: "bad" };
  if (status !== "completed" && status !== "processed") return { label: "Analysing…", tone: "busy" };
  switch (finalStatus) {
    case undefined: case null: return { label: "Done", tone: "ok" };
    case "RECOMMENDED": return { label: "Recommended", tone: "ok" };
    case "ESCALATED_HUMAN_REVIEW": return { label: "Needs review", tone: "warn" };
    case "NEEDS_CLARIFICATION": return { label: "Needs clarification", tone: "warn" };
    default: return { label: "No recommendation", tone: "bad" };
  }
}

export function StatusPill({ status, finalStatus }: { status: string; finalStatus?: FinalStatus | null }) {
  const { label, tone } = statusLabel(status, finalStatus);
  return <span className={`pill pill-${tone}`}><span className="lamp" aria-hidden="true" />{label}</span>;
}

export function MockBanner() {
  return (
    <div className="mock-banner" role="alert">
      MOCK DATA: in-browser mock API (VITE_API_MODE=mock). Station coordinates are REAL GTFS; all times and
      figures are illustrative placeholders, not RailMind results.
    </div>
  );
}
