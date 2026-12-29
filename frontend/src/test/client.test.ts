import { describe, expect, it, vi } from "vitest";
import { ApiError, HttpApiClient } from "../api/client";

const json = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

describe("HttpApiClient", () => {
  it("calls /api/v1 paths without any API key header", async () => {
    const fetchFn = vi.fn(async () => json(200, { items: [], total: 0 }));
    const c = new HttpApiClient("/api/v1", fetchFn as unknown as typeof fetch);
    await c.listDisruptions(50, 0);
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/disruptions?limit=50&offset=0");
    expect(JSON.stringify(init.headers ?? {})).not.toMatch(/api-key/i);
  });

  it("posts JSON bodies", async () => {
    const fetchFn = vi.fn(async () => json(201, { id: "d1" }));
    const c = new HttpApiClient("/api/v1", fetchFn as unknown as typeof fetch);
    await c.approveRun("r1", { operator: "dispatcher-1" });
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/runs/r1/approve");
    expect(init.method).toBe("POST");
    expect(init.body).toBe(JSON.stringify({ operator: "dispatcher-1" }));
  });

  it("maps the error envelope to ApiError (code, message, request_id, details)", async () => {
    const fetchFn = vi.fn(async () => json(409, {
      error: { code: "INVALID_STATE_TRANSITION", message: "not pending", request_id: "req-1", details: null },
    }));
    const c = new HttpApiClient("/api/v1", fetchFn as unknown as typeof fetch);
    const err = await c.rejectRun("r1", { operator: "x" }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 409, code: "INVALID_STATE_TRANSITION", message: "not pending", requestId: "req-1" });
  });

  it("keeps validation details", async () => {
    const details = [{ loc: ["body", "delay_min"], msg: "required", type: "value_error" }];
    const fetchFn = vi.fn(async () => json(422, { error: { code: "VALIDATION_ERROR", message: "invalid", request_id: "r", details } }));
    const err = await new HttpApiClient("/api/v1", fetchFn as unknown as typeof fetch)
      .createDisruption({} as never).catch((e) => e);
    expect(err.code).toBe("VALIDATION_ERROR");
    expect(err.details).toEqual(details);
  });

  it("handles non-envelope error bodies and network failures", async () => {
    const html = vi.fn(async () => new Response("<html>bad gateway</html>", { status: 502, statusText: "Bad Gateway",
      headers: { "X-Request-ID": "abc" } }));
    const e1 = await new HttpApiClient("/api/v1", html as unknown as typeof fetch).getRun("r").catch((e) => e);
    expect(e1).toMatchObject({ status: 502, code: "HTTP_502", requestId: "abc" });
    const down = vi.fn(async () => { throw new TypeError("Failed to fetch"); });
    const e2 = await new HttpApiClient("/api/v1", down as unknown as typeof fetch).getRun("r").catch((e) => e);
    expect(e2).toMatchObject({ status: 0, code: "NETWORK_ERROR" });
  });
});
