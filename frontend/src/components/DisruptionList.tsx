import type { DisruptionOut } from "../api/types";
import { StatusPill } from "./Badges";

export function DisruptionList({ items, selectedId, onSelect, loading }: {
  items: DisruptionOut[]; total?: number; selectedId: string | null; onSelect: (d: DisruptionOut) => void; loading: boolean;
}) {
  return (
    <section className="card" aria-label="Execution history">
      <h3>Recent</h3>
      {loading && items.length === 0 && <p className="muted small">Loading…</p>}
      {!loading && items.length === 0 && <p className="muted small">No disruption events yet.</p>}
      <ul className="history">
        {items.map((d) => (
          <li key={d.id}>
            <button type="button" className={`history-item ${d.id === selectedId ? "selected" : ""}`}
              aria-pressed={d.id === selectedId} title={d.event_id} onClick={() => onSelect(d)}>
              <span>
                {d.event.origin} → {d.event.destination} {d.event.departure_time}
                <span className="muted"> · {d.event.kind === "delay" ? `+${d.event.delay_min} min` : "cancelled"}</span>
              </span>
              <StatusPill status={d.status} />
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
