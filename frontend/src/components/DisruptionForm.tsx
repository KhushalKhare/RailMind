import { useState } from "react";
import type { DisruptionOut, RailMindApi } from "../api/types";
import { suggestEventId, validateEventForm, type EventForm, type FieldErrors } from "../validation";
import { ErrorBox } from "./ErrorBox";

const INITIAL: Omit<EventForm, "event_id"> = {
  source: "simulator", service_date: "2027-01-07", origin: "Peine", destination: "Wolfsburg",
  departure_time: "07:23", line: "", kind: "delay", delay_min: "30",
};

export function DisruptionForm({ api, onCreated, knownIds }: {
  api: RailMindApi;
  onCreated: (d: DisruptionOut, duplicate: boolean) => void;
  knownIds?: ReadonlySet<string>;
}) {
  const [form, setForm] = useState<EventForm>(() => ({
    ...INITIAL, event_id: suggestEventId(INITIAL.service_date, INITIAL.origin, INITIAL.departure_time),
  }));
  const [errors, setErrors] = useState<FieldErrors>({});
  const [apiError, setApiError] = useState<unknown>(null);
  const [submitting, setSubmitting] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  const set = (k: keyof EventForm) => (e: { target: { value: string } }) => {
    const v = e.target.value;
    setForm((f) => ({ ...f, [k]: v, ...(k === "kind" && v === "cancellation" ? { delay_min: "" } : {}),
      ...(k === "kind" && v === "delay" && !f.delay_min ? { delay_min: "30" } : {}) }));
  };

  const submit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    setNotice(null);
    setApiError(null);
    // the event id is the idempotency key: generated here, never typed by the user
    const { errors: errs, value } = validateEventForm(form);
    setErrors(errs);
    if (!value) return;
    setSubmitting(true);
    try {
      const d = await api.createDisruption(value);
      const duplicate = knownIds?.has(d.id) ?? false;
      setNotice(duplicate ? "Already analysed — showing the existing result." : "Analysis started.");
      onCreated(d, duplicate);
      setForm((f) => ({ ...f, event_id: suggestEventId(f.service_date, f.origin, f.departure_time) }));
    } catch (e) {
      setApiError(e);
    } finally {
      setSubmitting(false);
    }
  };

  const field = (k: keyof EventForm, label: string, input: React.ReactNode, wide = false) => (
    <label className={`field ${errors[k] ? "invalid" : ""} ${wide ? "wide" : ""}`}>
      <span>{label}</span>
      {input}
      {errors[k] && <span className="field-error" role="alert">{errors[k]}</span>}
    </label>
  );
  const hiddenErrors = (["event_id", "source"] as const).map((k) => errors[k]).filter(Boolean);

  return (
    <form className="card" onSubmit={submit} noValidate aria-label="Create simulated disruption">
      <h3>Report a disruption</h3>
      <div className="form-grid">
        {field("origin", "From", <input aria-label="Origin" value={form.origin} onChange={set("origin")} />)}
        {field("destination", "To", <input aria-label="Destination" value={form.destination} onChange={set("destination")} />)}
        {field("departure_time", "Departure", (
          <input aria-label="Departure time" placeholder="07:23" value={form.departure_time} onChange={set("departure_time")} />
        ))}
        {field("line", "Line", <input aria-label="Line" placeholder="optional" value={form.line} onChange={set("line")} />)}
        {field("service_date", "Date", (
          <input aria-label="Service date" type="date" value={form.service_date} onChange={set("service_date")} />
        ))}
        {field("kind", "Type", (
          <select aria-label="Kind" value={form.kind} onChange={set("kind")}>
            <option value="delay">Delay</option>
            <option value="cancellation">Cancelled</option>
          </select>
        ))}
        {form.kind === "delay" && field("delay_min", "Delay (min)", (
          <input aria-label="Delay minutes" inputMode="numeric" value={form.delay_min} onChange={set("delay_min")} />
        ))}
      </div>
      {hiddenErrors.map((m) => <p key={m} className="field-error" role="alert">{m}</p>)}
      <button type="submit" aria-label="Submit simulated event" disabled={submitting}>
        {submitting ? "Starting…" : "Analyse disruption"}
      </button>
      {notice && <p className="notice small" role="status">{notice}</p>}
      <ErrorBox error={apiError} title="Not accepted" />
    </form>
  );
}
