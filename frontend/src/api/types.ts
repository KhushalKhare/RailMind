// Types of the RailMind API v1 (docs/API_CONTRACT.md, cross-checked with src/railmind/api/schemas.py).
// Data honesty: disruptions are SIMULATED, passenger numbers SYNTHETIC, timetable data REAL (GTFS).

export type Source = "simulator" | "operator";
export type DisruptionKind = "delay" | "cancellation";
export type RunStatus = "queued" | "running" | "completed" | "failed";
export type FinalStatus =
  | "RECOMMENDED"
  | "ESCALATED_HUMAN_REVIEW"
  | "NEEDS_CLARIFICATION"
  | "UNKNOWN"
  | "ERROR"
  | "LIMIT_REACHED"
  | "INVALID_INPUT";
export type ApprovalState = "not_applicable" | "pending" | "approved" | "rejected";
export type LlmMode = "mock" | "groq";
export type Verdict = "PASS" | "FAIL" | "UNKNOWN";

export interface DisruptionEventIn {
  event_id: string;
  source: Source;
  service_date: string;
  origin: string;
  destination: string;
  departure_time: string;
  line?: string | null;
  kind: DisruptionKind;
  delay_min?: number | null;
}

export interface DisruptionOut {
  id: string;
  event_id: string;
  source: Source;
  data_class: "simulated";
  event: DisruptionEventIn;
  status: "accepted" | "processing" | "processed" | "failed";
  run_id: string;
  created_at: string;
}

export interface DisruptionList {
  items: DisruptionOut[];
  total: number;
}

export interface RunMetrics {
  llm_calls: number;
  tool_calls: number;
  tokens_total: number;
  latency_ms: number;
  estimated_cost_usd: number;
}

export interface ApprovalDecisionOut {
  id: string;
  run_id: string;
  decision: "approved" | "rejected";
  operator: string;
  comment: string | null;
  recommendation_sha256: string;
  decided_at: string;
  note: string;
}

export interface RunOut {
  id: string;
  disruption_id: string;
  thread_id: string;
  status: RunStatus;
  final_status: FinalStatus | null;
  approval_state: ApprovalState;
  llm_mode: LlmMode;
  trace_id: string | null;
  attempt: number;
  metrics: RunMetrics | null;
  error: { code: string; message: string } | null;
  decisions: ApprovalDecisionOut[];
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface StrategyOut {
  strategy: string;
  name: string;
  applicable: boolean;
  reason?: string | null;
  total_passenger_hours?: number | null;
  stranded_passengers?: number | null;
  average_delay_min?: number | null;
  affected_passengers?: number | null;
  improvement_vs_A_passenger_hours?: number | null;
  rank?: number | null;
}

export interface JourneyLeg {
  trip_id: string;
  line: string | null;
  from: string;
  to: string;
  dep: string;
  arr: string;
}

export interface RecommendationOut {
  strategy: string;
  name: string;
  journey: { departure: string; arrival: string; legs: JourneyLeg[] };
  passenger_hours_saved_vs_A: number | null;
  verification: { verdict: Verdict; checks_passed: number; checks_total: number };
}

export interface RouteStop {
  station_id: string;
  name: string;
  lat: number;
  lon: number;
  arrival: string | null;
  departure: string | null;
}

export interface RouteOut {
  label: string;
  stops: RouteStop[];
}

export interface AlternativeRouteOut extends RouteOut {
  journey_id: string;
}

export interface RoutesOut {
  original: RouteOut | null;
  recommended: RouteOut | null;
  alternatives: AlternativeRouteOut[];
}

export interface RunResultOut {
  run_id: string;
  final_status: FinalStatus;
  llm_mode: LlmMode;
  data_labels: Record<string, string>;
  disruption: {
    kind: DisruptionKind;
    delay_min: number | null;
    trip_id: string;
    line: string | null;
    from_station: string | null;
    scheduled_departure: string | null;
  } | null;
  affected_connections: {
    missed_connections_count: number | null;
    items: Record<string, unknown>[];
  } | null;
  strategies: StrategyOut[];
  recommendation: RecommendationOut | null;
  verification: { verdict: Verdict; checks: { check: string; verdict: Verdict; detail: string }[] } | null;
  routes: RoutesOut;
  clarification: { question: string } | null;
  message: string | null;
}

export interface ApprovalIn {
  operator: string;
  comment?: string | null;
}

export interface ResumeIn {
  answer: string;
}

export interface ErrorEnvelope {
  error: { code: string; message: string; request_id: string; details: unknown[] | null };
}

export interface RailMindApi {
  readonly mode: "real" | "mock";
  createDisruption(event: DisruptionEventIn): Promise<DisruptionOut>;
  listDisruptions(limit?: number, offset?: number): Promise<DisruptionList>;
  getDisruption(id: string): Promise<DisruptionOut>;
  getRun(id: string): Promise<RunOut>;
  getRunResult(id: string): Promise<RunResultOut>;
  resumeRun(id: string, body: ResumeIn): Promise<RunOut>;
  approveRun(id: string, body: ApprovalIn): Promise<ApprovalDecisionOut>;
  rejectRun(id: string, body: ApprovalIn): Promise<ApprovalDecisionOut>;
}

export const ACTIVE_RUN_STATUSES: readonly RunStatus[] = ["queued", "running"];
