/**
 * MOCK API implementation — used only when VITE_API_MODE=mock (the UI then shows a "MOCK DATA" banner).
 *
 * Provenance of the fixtures:
 *  - Station names, ids and coordinates: REAL, copied from stops.txt of the pinned GTFS feed
 *    (data/raw/gtfs/latest.zip, feed_version latest-free-20261226).
 *  - Times, routes, passenger figures and verification checks: ILLUSTRATIVE PLACEHOLDERS shaped like the
 *    API contract. They were not computed by RailMind and are not timetable facts or real savings.
 */
import { ApiError } from "./client";
import type {
  ApprovalDecisionOut, ApprovalIn, DisruptionEventIn, DisruptionList, DisruptionOut, RailMindApi,
  ResumeIn, RouteOut, RouteStop, RunOut, RunResultOut,
} from "./types";
import { validateEventForm } from "../validation";

type Station = Omit<RouteStop, "arrival" | "departure">;

// REAL GTFS stops (first platform row per station in stops.txt).
export const MOCK_STATIONS: Record<string, Station> = {
  "Hannover Hbf": { station_id: "1cyc", name: "Hannover Hbf", lat: 52.376762, lon: 9.741021 },
  Lehrte: { station_id: "csdf", name: "Lehrte", lat: 52.37663, lon: 9.974031 },
  Peine: { station_id: "4yua", name: "Peine", lat: 52.318943, lon: 10.232145 },
  "Braunschweig Hbf": { station_id: "2l4n", name: "Braunschweig Hbf", lat: 52.25233, lon: 10.540688 },
  Gifhorn: { station_id: "10jc", name: "Gifhorn", lat: 52.45575, lon: 10.546051 },
  Fallersleben: { station_id: "5sh6", name: "Fallersleben", lat: 52.424137, lon: 10.716946 },
  "Wolfsburg Hbf": { station_id: "41pk", name: "Wolfsburg Hbf", lat: 52.42929, lon: 10.787536 },
};

const ALIASES: Record<string, string> = {
  hannover: "Hannover Hbf", "hannover hbf": "Hannover Hbf", lehrte: "Lehrte", peine: "Peine",
  braunschweig: "Braunschweig Hbf", "braunschweig hbf": "Braunschweig Hbf", gifhorn: "Gifhorn",
  fallersleben: "Fallersleben", wolfsburg: "Wolfsburg Hbf", "wolfsburg hbf": "Wolfsburg Hbf",
};

export function resolveMockStation(name: string): string | null {
  return ALIASES[name.trim().toLowerCase()] ?? null;
}

const DATA_LABELS: Record<string, string> = {
  real: "Timetable and station coordinates from the pinned GTFS dataset.",
  derived: "Connections, journeys and checks computed deterministically from the REAL timetable.",
  synthetic: "Passenger numbers are SYNTHETIC assumptions; the dataset contains no demand data.",
  simulated: "The disruption event and the strategy outcomes are SIMULATED.",
};

function addMin(hhmm: string, minutes: number): string {
  const [h, m] = hhmm.split(":").map(Number);
  const t = h * 60 + m + minutes;
  return `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`;
}

function route(label: string, start: string, path: [string, number][]): RouteOut {
  // path: [station name, minutes after start]
  return {
    label,
    stops: path.map(([name, off], i) => {
      const t = addMin(start, off);
      return { ...MOCK_STATIONS[name], arrival: i === 0 ? null : t, departure: i === path.length - 1 ? null : t };
    }),
  };
}

function mockSha(seed: string): string {
  // Deterministic placeholder hex (NOT a real SHA-256 of a recommendation).
  let h = 0x811c9dc5;
  let out = "";
  for (let r = 0; r < 8; r++) {
    for (const ch of seed + r) h = Math.imul(h ^ ch.charCodeAt(0), 0x01000193) >>> 0;
    out += h.toString(16).padStart(8, "0");
  }
  return out;
}

type Outcome = "RECOMMENDED" | "ESCALATED_HUMAN_REVIEW" | "NEEDS_CLARIFICATION";

interface MockRunState {
  run: RunOut;
  polls: number;
  outcome: Outcome;
  event: DisruptionEventIn;
}

function buildResult(s: MockRunState): RunResultOut {
  const ev = s.event;
  const dep = ev.departure_time;
  const origin = resolveMockStation(ev.origin) ?? ev.origin;
  const base = {
    run_id: s.run.id,
    llm_mode: "mock" as const,
    data_labels: DATA_LABELS,
    disruption: {
      kind: ev.kind, delay_min: ev.delay_min ?? null, trip_id: "mock-trip-1", line: ev.line ?? null,
      from_station: origin, scheduled_departure: dep,
    },
  };
  if (s.outcome === "NEEDS_CLARIFICATION") {
    return {
      ...base, final_status: "NEEDS_CLARIFICATION", disruption: null, affected_connections: null, strategies: [],
      recommendation: null, verification: null, routes: { original: null, recommended: null, alternatives: [] },
      clarification: {
        question: `The station "${resolveMockStation(ev.origin) ? ev.destination : ev.origin}" could not be resolved `
          + "in the corridor dataset. Which station did you mean (e.g. Wolfsburg Hbf or Braunschweig Hbf)?",
      },
      message: "Clarification needed before the agent can continue.",
    };
  }
  const original = route("disrupted train", dep, [["Peine", 0], ["Braunschweig Hbf", 11], ["Gifhorn", 29], ["Wolfsburg Hbf", 44]]);
  const affected = {
    missed_connections_count: 2,
    items: [
      { station_id: "2l4n", station: "Braunschweig Hbf", feeder_arrival_planned: addMin(dep, 11),
        feeder_arrival_new: ev.kind === "delay" ? addMin(dep, 11 + (ev.delay_min ?? 0)) : null,
        connecting_line: "RB", connecting_departure: addMin(dep, 17), connecting_destination: "Hannover Hbf",
        planned_slack_min: 6, new_slack_min: ev.kind === "delay" ? 6 - (ev.delay_min ?? 0) : null, hold_needed_min: 24 },
      { station_id: "41pk", station: "Wolfsburg Hbf", feeder_arrival_planned: addMin(dep, 44),
        connecting_line: "RE", connecting_departure: addMin(dep, 52), connecting_destination: "Fallersleben",
        planned_slack_min: 8 },
    ],
  };
  if (s.outcome === "ESCALATED_HUMAN_REVIEW") {
    return {
      ...base, final_status: "ESCALATED_HUMAN_REVIEW", affected_connections: affected,
      strategies: [
        { strategy: "A", name: "no intervention", applicable: true, reason: null, total_passenger_hours: 310.0,
          stranded_passengers: 40, average_delay_min: 75.0, affected_passengers: 240, improvement_vs_A_passenger_hours: 0, rank: 1 },
        { strategy: "B", name: "rerouting", applicable: false, reason: "No feasible alternative journey within the search window.",
          total_passenger_hours: null, stranded_passengers: null, average_delay_min: null, affected_passengers: null,
          improvement_vs_A_passenger_hours: null, rank: null },
        { strategy: "C", name: "hold connection", applicable: false, reason: "Holding is not applicable to a cancelled train.",
          total_passenger_hours: null, stranded_passengers: null, average_delay_min: null, affected_passengers: null,
          improvement_vs_A_passenger_hours: null, rank: null },
      ],
      recommendation: null,
      verification: { verdict: "FAIL", checks: [
        { check: "feasible_alternative_exists", verdict: "FAIL", detail: "No verified feasible journey found." },
        { check: "stations_in_corridor", verdict: "PASS", detail: "All stations resolved." },
      ] },
      routes: { original, recommended: null, alternatives: [] },
      clarification: null,
      message: "No verified feasible recommendation. Escalated to human review.",
    };
  }
  const recommended = route("strategy B", addMin(dep, 15), [["Peine", 0], ["Lehrte", 12], ["Gifhorn", 48], ["Wolfsburg Hbf", 65]]);
  const checks = [
    { check: "journey_exists_in_timetable", verdict: "PASS" as const, detail: "All legs found in the timetable." },
    { check: "transfer_times_feasible", verdict: "PASS" as const, detail: "Transfers meet the minimum transfer time." },
    { check: "stations_in_corridor", verdict: "PASS" as const, detail: "All stations resolved." },
    { check: "strategy_ranking_consistent", verdict: "PASS" as const, detail: "Recommended strategy has rank 1." },
    { check: "passenger_hours_recomputed", verdict: "PASS" as const, detail: "Independent recomputation matches." },
  ];
  return {
    ...base, final_status: "RECOMMENDED", affected_connections: affected,
    strategies: [
      { strategy: "A", name: "no intervention", applicable: true, reason: null, total_passenger_hours: 210.8,
        stranded_passengers: 0, average_delay_min: 60.0, affected_passengers: 240, improvement_vs_A_passenger_hours: 0.0, rank: 3 },
      { strategy: "B", name: "rerouting", applicable: true, reason: null, total_passenger_hours: 133.3,
        stranded_passengers: 0, average_delay_min: 33.3, affected_passengers: 240, improvement_vs_A_passenger_hours: 77.5, rank: 1 },
      { strategy: "C", name: "hold connection", applicable: true, reason: null, total_passenger_hours: 180.2,
        stranded_passengers: 0, average_delay_min: 45.1, affected_passengers: 240, improvement_vs_A_passenger_hours: 30.6, rank: 2 },
    ],
    recommendation: {
      strategy: "B", name: "rerouting",
      journey: { departure: addMin(dep, 15), arrival: addMin(dep, 80), legs: [
        { trip_id: "mock-trip-2", line: "S3", from: "Peine", to: "Lehrte", dep: addMin(dep, 15), arr: addMin(dep, 27) },
        { trip_id: "mock-trip-3", line: "RB", from: "Lehrte", to: "Wolfsburg Hbf", dep: addMin(dep, 33), arr: addMin(dep, 80) },
      ] },
      passenger_hours_saved_vs_A: 77.5,
      verification: { verdict: "PASS", checks_passed: checks.length, checks_total: checks.length },
    },
    verification: { verdict: "PASS", checks },
    routes: {
      original, recommended,
      alternatives: [{ journey_id: "j_mock_1", ...route("alternative 1", addMin(dep, 30),
        [["Peine", 0], ["Braunschweig Hbf", 12], ["Fallersleben", 40], ["Wolfsburg Hbf", 47]]) }],
    },
    clarification: null,
    message: null,
  };
}

function pickOutcome(ev: DisruptionEventIn): Outcome {
  if (!resolveMockStation(ev.origin) || !resolveMockStation(ev.destination)) return "NEEDS_CLARIFICATION";
  return ev.kind === "cancellation" ? "ESCALATED_HUMAN_REVIEW" : "RECOMMENDED";
}

const canonical = (e: DisruptionEventIn) =>
  JSON.stringify({ ...e, line: e.line ?? null, delay_min: e.delay_min ?? null },
    ["event_id", "source", "service_date", "origin", "destination", "departure_time", "line", "kind", "delay_min"]);

/** In-memory mock. Each getRun() advances queued → running → completed so polling can be exercised. */
export class MockApiClient implements RailMindApi {
  readonly mode = "mock" as const;
  private disruptions: DisruptionOut[] = [];
  private runs = new Map<string, MockRunState>();
  private seq = 0;
  private readonly delayMs: number;
  private readonly now: () => Date;

  constructor(opts: { seed?: boolean; delayMs?: number; now?: () => Date } = {}) {
    this.delayMs = opts.delayMs ?? 150;
    this.now = opts.now ?? (() => new Date());
    if (opts.seed !== false) this.seedDemo();
  }

  private id(): string {
    this.seq += 1;
    const n = this.seq.toString(16).padStart(12, "0");
    return `00000000-0000-4000-8000-${n}`;
  }

  private wait<T>(value: () => T): Promise<T> {
    return new Promise((resolve, reject) => {
      const run = () => { try { resolve(structuredClone(value())); } catch (e) { reject(e); } };
      if (this.delayMs <= 0) queueMicrotask(run); else setTimeout(run, this.delayMs);
    });
  }

  private err(status: number, code: string, message: string, details: unknown[] | null = null): ApiError {
    return new ApiError(status, code, message, `mock-${this.seq}`, details);
  }

  private seedDemo() {
    const d = this.insert({
      event_id: "sim-demo-peine-wolfsburg", source: "simulator", service_date: "2027-01-07", origin: "Peine",
      destination: "Wolfsburg", departure_time: "07:23", line: "RE60", kind: "delay", delay_min: 30,
    });
    const s = this.runs.get(d.run_id)!;
    s.polls = 99;
    this.finish(s);
  }

  private insert(ev: DisruptionEventIn): DisruptionOut {
    const runId = this.id();
    const d: DisruptionOut = {
      id: this.id(), event_id: ev.event_id, source: ev.source, data_class: "simulated", event: ev,
      status: "accepted", run_id: runId, created_at: this.now().toISOString(),
    };
    const run: RunOut = {
      id: runId, disruption_id: d.id, thread_id: `thr_mock_${this.seq}`, status: "queued", final_status: null,
      approval_state: "not_applicable", llm_mode: "mock", trace_id: null, attempt: 1, metrics: null, error: null,
      decisions: [], created_at: d.created_at, started_at: null, finished_at: null,
    };
    this.disruptions.unshift(d);
    this.runs.set(runId, { run, polls: 0, outcome: pickOutcome(ev), event: ev });
    return d;
  }

  private finish(s: MockRunState) {
    const r = s.run;
    r.status = "completed";
    r.final_status = s.outcome;
    r.approval_state = s.outcome === "NEEDS_CLARIFICATION" ? "not_applicable" : "pending";
    r.started_at = r.started_at ?? r.created_at;
    r.finished_at = this.now().toISOString();
    r.metrics = { llm_calls: 4, tool_calls: 4, tokens_total: 0, latency_ms: 812.4, estimated_cost_usd: 0 };
    const d = this.disruptions.find((x) => x.run_id === r.id);
    if (d) d.status = "processed";
  }

  private advance(s: MockRunState) {
    if (s.run.status === "completed" || s.run.status === "failed") return;
    s.polls += 1;
    const d = this.disruptions.find((x) => x.run_id === s.run.id);
    if (s.polls === 1) {
      s.run.status = "running";
      s.run.started_at = this.now().toISOString();
      if (d) d.status = "processing";
    } else if (s.polls >= 2) {
      this.finish(s);
    }
  }

  private state(id: string): MockRunState {
    const s = this.runs.get(id);
    if (!s) throw this.err(404, "NOT_FOUND", "Run not found.");
    return s;
  }

  createDisruption(event: DisruptionEventIn): Promise<DisruptionOut> {
    return this.wait(() => {
      const f = (v: unknown) => (v === undefined || v === null ? "" : String(v));
      const { errors, value } = validateEventForm({
        event_id: f(event.event_id), source: f(event.source), service_date: f(event.service_date),
        origin: f(event.origin), destination: f(event.destination), departure_time: f(event.departure_time),
        line: f(event.line), kind: f(event.kind), delay_min: f(event.delay_min),
      });
      if (!value) {
        throw this.err(422, "VALIDATION_ERROR", "Request validation failed.",
          Object.entries(errors).map(([loc, msg]) => ({ loc: ["body", loc], msg })));
      }
      const existing = this.disruptions.find((d) => d.event_id === value.event_id);
      if (existing) {
        if (canonical(existing.event) === canonical(value)) return existing;
        throw this.err(409, "DUPLICATE_EVENT_CONFLICT", "event_id already used with a different payload.");
      }
      return this.insert(value);
    });
  }

  listDisruptions(limit = 50, offset = 0): Promise<DisruptionList> {
    return this.wait(() => ({ items: this.disruptions.slice(offset, offset + limit), total: this.disruptions.length }));
  }

  getDisruption(id: string): Promise<DisruptionOut> {
    return this.wait(() => {
      const d = this.disruptions.find((x) => x.id === id);
      if (!d) throw this.err(404, "NOT_FOUND", "Disruption not found.");
      return d;
    });
  }

  getRun(id: string): Promise<RunOut> {
    return this.wait(() => {
      const s = this.state(id);
      this.advance(s);
      return s.run;
    });
  }

  getRunResult(id: string): Promise<RunResultOut> {
    return this.wait(() => {
      const s = this.state(id);
      if (s.run.status !== "completed") throw this.err(409, "INVALID_STATE_TRANSITION", "Run is not completed yet.");
      return buildResult(s);
    });
  }

  resumeRun(id: string, body: ResumeIn): Promise<RunOut> {
    return this.wait(() => {
      const s = this.state(id);
      if (s.run.final_status !== "NEEDS_CLARIFICATION") {
        throw this.err(409, "INVALID_STATE_TRANSITION", "Only a run that needs clarification can be resumed.");
      }
      if (!body.answer?.trim() || body.answer.length > 500) {
        throw this.err(422, "VALIDATION_ERROR", "answer must be 1..500 characters.");
      }
      const resolved = resolveMockStation(body.answer) ?? "Wolfsburg Hbf";
      if (!resolveMockStation(s.event.origin)) s.event = { ...s.event, origin: resolved };
      else s.event = { ...s.event, destination: resolved };
      s.outcome = pickOutcome(s.event);
      Object.assign(s.run, { status: "queued", final_status: null, approval_state: "not_applicable",
        attempt: s.run.attempt + 1, finished_at: null });
      s.polls = 0;
      return s.run;
    });
  }

  private decide(id: string, body: ApprovalIn, decision: "approved" | "rejected"): Promise<ApprovalDecisionOut> {
    return this.wait(() => {
      const s = this.state(id);
      const r = s.run;
      if (r.approval_state !== "pending" || (decision === "approved" && r.final_status !== "RECOMMENDED")) {
        throw this.err(409, "INVALID_STATE_TRANSITION",
          `Cannot ${decision === "approved" ? "approve" : "reject"} a run in approval state '${r.approval_state}'.`);
      }
      if (!body.operator || !/^[A-Za-z0-9._ -]{1,64}$/.test(body.operator)) {
        throw this.err(422, "VALIDATION_ERROR", "operator is invalid.");
      }
      const out: ApprovalDecisionOut = {
        id: this.id(), run_id: r.id, decision, operator: body.operator, comment: body.comment ?? null,
        recommendation_sha256: mockSha(r.id), decided_at: this.now().toISOString(),
        note: "Decision recorded only. No railway operation was executed.",
      };
      r.decisions.push(out);
      r.approval_state = decision;
      return out;
    });
  }

  approveRun(id: string, body: ApprovalIn) { return this.decide(id, body, "approved"); }
  rejectRun(id: string, body: ApprovalIn) { return this.decide(id, body, "rejected"); }
}
