import type {
  ApprovalDecisionOut, ApprovalIn, DisruptionEventIn, DisruptionList, DisruptionOut,
  RailMindApi, ResumeIn, RunOut, RunResultOut,
} from "./types";

/** An API failure carrying the contract's error envelope (code + message + request_id). */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly details: unknown[] | null;

  constructor(status: number, code: string, message: string, requestId: string | null = null,
              details: unknown[] | null = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    this.details = details;
  }
}

function isEnvelope(x: unknown): x is { error: { code: string; message: string; request_id?: string; details?: unknown[] | null } } {
  if (typeof x !== "object" || x === null || !("error" in x)) return false;
  const e = (x as { error: unknown }).error;
  return typeof e === "object" && e !== null
    && typeof (e as { code?: unknown }).code === "string"
    && typeof (e as { message?: unknown }).message === "string";
}

/** Turns a non-2xx response into an ApiError; tolerates bodies that are not the envelope. */
export async function toApiError(res: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (isEnvelope(body)) {
    const e = body.error;
    return new ApiError(res.status, e.code, e.message, e.request_id ?? res.headers.get("X-Request-ID"),
      Array.isArray(e.details) ? e.details : null);
  }
  return new ApiError(res.status, `HTTP_${res.status}`, res.statusText || "Unexpected response from the API",
    res.headers.get("X-Request-ID"));
}

/**
 * Real HTTP client. It never holds an API key: the Vite dev proxy / nginx add X-API-Key server-side.
 */
export class HttpApiClient implements RailMindApi {
  readonly mode = "real" as const;
  private readonly base: string;
  private readonly fetchFn: typeof fetch;

  constructor(base = "/api/v1", fetchFn: typeof fetch = (...a) => fetch(...a)) {
    this.base = base.replace(/\/$/, "");
    this.fetchFn = fetchFn;
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await this.fetchFn(`${this.base}${path}`, {
        method,
        headers: body === undefined ? { Accept: "application/json" }
          : { Accept: "application/json", "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new ApiError(0, "NETWORK_ERROR", "The RailMind API is unreachable.");
    }
    if (!res.ok) throw await toApiError(res);
    try {
      return (await res.json()) as T;
    } catch {
      throw new ApiError(res.status, "INVALID_RESPONSE", "The API returned a response that is not JSON.");
    }
  }

  createDisruption(event: DisruptionEventIn) { return this.request<DisruptionOut>("POST", "/disruptions", event); }
  listDisruptions(limit = 50, offset = 0) {
    return this.request<DisruptionList>("GET", `/disruptions?limit=${limit}&offset=${offset}`);
  }
  getDisruption(id: string) { return this.request<DisruptionOut>("GET", `/disruptions/${encodeURIComponent(id)}`); }
  getRun(id: string) { return this.request<RunOut>("GET", `/runs/${encodeURIComponent(id)}`); }
  getRunResult(id: string) { return this.request<RunResultOut>("GET", `/runs/${encodeURIComponent(id)}/result`); }
  resumeRun(id: string, body: ResumeIn) { return this.request<RunOut>("POST", `/runs/${encodeURIComponent(id)}/resume`, body); }
  approveRun(id: string, body: ApprovalIn) {
    return this.request<ApprovalDecisionOut>("POST", `/runs/${encodeURIComponent(id)}/approve`, body);
  }
  rejectRun(id: string, body: ApprovalIn) {
    return this.request<ApprovalDecisionOut>("POST", `/runs/${encodeURIComponent(id)}/reject`, body);
  }
}
