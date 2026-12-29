import { useCallback, useEffect, useMemo, useState } from "react";
import type { DisruptionOut, RailMindApi } from "./api/types";
import { MockBanner } from "./components/Badges";
import { DisruptionForm } from "./components/DisruptionForm";
import { DisruptionList } from "./components/DisruptionList";
import { ErrorBox } from "./components/ErrorBox";
import { RunDetail } from "./components/RunDetail";

export function App({ api }: { api: RailMindApi }) {
  const [items, setItems] = useState<DisruptionOut[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState<unknown>(null);
  const [selected, setSelected] = useState<DisruptionOut | null>(null);

  const reload = useCallback(async () => {
    try {
      const res = await api.listDisruptions(50, 0);
      setItems(res.items);
      setTotal(res.total);
      setListError(null);
    } catch (e) {
      setListError(e);
    } finally {
      setLoading(false);
    }
  }, [api]);

  useEffect(() => { void reload(); }, [reload]);

  const knownIds = useMemo(() => new Set(items.map((d) => d.id)), [items]);

  return (
    <div className="app">
      {api.mode === "mock" && <MockBanner />}
      <header className="topbar">
        <h1>RailMind</h1>
        <span className="muted">Hannover – Lehrte – Peine – Braunschweig – Wolfsburg</span>
      </header>
      <main className="layout">
        <aside>
          <DisruptionForm api={api} knownIds={knownIds} onCreated={(d) => { setSelected(d); void reload(); }} />
          <ErrorBox error={listError} title="Could not load disruptions" />
          <DisruptionList items={items} total={total} selectedId={selected?.id ?? null} loading={loading}
            onSelect={setSelected} />
        </aside>
        <section>
          {selected ? <RunDetail key={selected.id} api={api} disruption={selected} onRunChanged={() => void reload()} />
            : <p className="empty muted">Report a disruption or pick one from the list to see the recommendation.</p>}
        </section>
      </main>
      <footer className="footer muted small">
        Simulated disruption events · real GTFS timetable · synthetic passenger numbers · decisions are recorded only,
        no railway operation is executed.
      </footer>
    </div>
  );
}
