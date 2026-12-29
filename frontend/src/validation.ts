import type { ApprovalIn, DisruptionEventIn } from "./api/types";

// Mirrors DisruptionEventIn / ApprovalIn / ResumeIn in src/railmind/api/schemas.py.
// The server stays authoritative (service_date coverage, station resolution are checked there).
export const EVENT_ID_RE = /^[A-Za-z0-9._:-]+$/;
// Python's \w in str patterns is Unicode-aware: letters, digits and underscore of any script.
export const STATION_RE = /^[\p{L}\p{N}_ .,'()/-]+$/u;
export const TIME_RE = /^([0-3][0-9]|4[0-7]):[0-5][0-9]$/;
export const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
export const LINE_RE = /^[A-Za-z0-9 ]+$/;
export const OPERATOR_RE = /^[A-Za-z0-9._ -]+$/;

/** Raw form state: every field is a string as typed by the operator. */
export interface EventForm {
  event_id: string;
  source: string;
  service_date: string;
  origin: string;
  destination: string;
  departure_time: string;
  line: string;
  kind: string;
  delay_min: string;
}

export type FieldErrors = Partial<Record<keyof EventForm, string>>;

function isRealDate(s: string): boolean {
  if (!DATE_RE.test(s)) return false;
  const d = new Date(`${s}T00:00:00Z`);
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === s;
}

function checkStation(v: string): string | undefined {
  if (!v) return "Required.";
  if (v.length > 80) return "At most 80 characters.";
  if (!STATION_RE.test(v)) return "Letters, digits, spaces and . , ' ( ) / - only.";
  return undefined;
}

export function validateEventForm(f: EventForm): { errors: FieldErrors; value: DisruptionEventIn | null } {
  const e: FieldErrors = {};
  const t = (s: string) => s.trim();
  const eventId = t(f.event_id);
  if (!eventId) e.event_id = "Required.";
  else if (eventId.length > 64) e.event_id = "At most 64 characters.";
  else if (!EVENT_ID_RE.test(eventId)) e.event_id = "Only A-Z a-z 0-9 . _ : - allowed.";

  if (f.source !== "simulator" && f.source !== "operator") e.source = "Choose simulator or operator.";
  if (!isRealDate(t(f.service_date))) e.service_date = "Use a valid date YYYY-MM-DD.";

  const origin = t(f.origin);
  const destination = t(f.destination);
  const oe = checkStation(origin);
  if (oe) e.origin = oe;
  const de = checkStation(destination);
  if (de) e.destination = de;

  if (!TIME_RE.test(t(f.departure_time))) e.departure_time = "Use HH:MM (hours 00–47).";

  const line = t(f.line);
  if (line && (line.length > 16 || !LINE_RE.test(line))) e.line = "1–16 characters, letters, digits and spaces.";

  let delay: number | null = null;
  if (f.kind !== "delay" && f.kind !== "cancellation") {
    e.kind = "Choose delay or cancellation.";
  } else if (f.kind === "delay") {
    const raw = t(f.delay_min);
    if (!/^\d+$/.test(raw)) e.delay_min = "Required for a delay: whole minutes 1–240.";
    else {
      delay = Number(raw);
      if (delay < 1 || delay > 240) e.delay_min = "Must be between 1 and 240 minutes.";
    }
  } else if (t(f.delay_min) !== "") {
    e.delay_min = "Must be empty for a cancellation.";
  }

  if (Object.keys(e).length > 0) return { errors: e, value: null };
  const value: DisruptionEventIn = {
    event_id: eventId,
    source: f.source as DisruptionEventIn["source"],
    service_date: t(f.service_date),
    origin,
    destination,
    departure_time: t(f.departure_time),
    kind: f.kind as DisruptionEventIn["kind"],
  };
  if (line) value.line = line;
  if (f.kind === "delay") value.delay_min = delay;
  return { errors: {}, value };
}

export function validateApproval(operator: string, comment: string): { error: string | null; value: ApprovalIn | null } {
  const op = operator.trim();
  if (!op) return { error: "Operator id is required.", value: null };
  if (op.length > 64 || !OPERATOR_RE.test(op)) {
    return { error: "Operator id: 1–64 characters, A-Z a-z 0-9 . _ space -.", value: null };
  }
  const c = comment.trim();
  if (c.length > 500) return { error: "Comment: at most 500 characters.", value: null };
  return { error: null, value: c ? { operator: op, comment: c } : { operator: op } };
}

export function validateAnswer(answer: string): string | null {
  const a = answer.trim();
  if (!a) return "An answer is required.";
  if (a.length > 500) return "At most 500 characters.";
  return null;
}

/** Suggested idempotency key, e.g. sim-2027-01-07-peine-0723-k3f9. */
export function suggestEventId(serviceDate: string, origin: string, departure: string, rand = Math.random): string {
  const slug = origin.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 20);
  const suffix = Math.floor(rand() * 36 ** 4).toString(36).padStart(4, "0");
  const parts = ["sim", serviceDate || "date", slug || "station", departure.replace(":", "") || "0000", suffix];
  return parts.join("-").replace(/[^A-Za-z0-9._:-]/g, "").slice(0, 64);
}
