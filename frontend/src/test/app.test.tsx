import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("maplibre-gl", () => {
  class FakeMap { on() { return this; } addSource() {} addLayer() {} fitBounds() { return this; } remove() {} }
  class Marker { setLngLat() { return this; } addTo() { return this; } remove() {} }
  class LngLatBounds { extend() { return this; } }
  return { Map: FakeMap, Marker, LngLatBounds, setWorkerUrl: () => {} };
});

import { App } from "../App";
import { createApi } from "../api";
import { HttpApiClient } from "../api/client";
import { MockApiClient } from "../api/mock";
import type { RailMindApi } from "../api/types";

describe("API mode selection", () => {
  it("defaults to the real client and selects the mock only for VITE_API_MODE=mock", () => {
    expect(createApi(undefined)).toBeInstanceOf(HttpApiClient);
    expect(createApi("real")).toBeInstanceOf(HttpApiClient);
    expect(createApi("mock")).toBeInstanceOf(MockApiClient);
  });
});

describe("App", () => {
  it("shows the MOCK DATA banner in mock mode only", async () => {
    const { unmount } = render(<App api={new MockApiClient({ delayMs: 0 })} />);
    expect(screen.getByRole("alert", { name: "" })).toHaveTextContent(/MOCK DATA/);
    await screen.findByTitle("sim-demo-peine-wolfsburg");
    unmount();
    const real = { mode: "real", listDisruptions: vi.fn(async () => ({ items: [], total: 0 })) } as unknown as RailMindApi;
    render(<App api={real} />);
    expect(await screen.findByText(/No disruption events yet/)).toBeInTheDocument();
    expect(screen.queryByText(/MOCK DATA/)).toBeNull();
  });

  it("validates the form client-side before calling the API", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    const spy = vi.spyOn(api, "createDisruption");
    render(<App api={api} />);
    fireEvent.change(screen.getByLabelText("Delay minutes"), { target: { value: "500" } });
    fireEvent.change(screen.getByLabelText("Departure time"), { target: { value: "7:3" } });
    fireEvent.click(screen.getByRole("button", { name: /submit simulated event/i }));
    expect(await screen.findByText(/between 1 and 240/)).toBeInTheDocument();
    expect(screen.getByText(/HH:MM/, { selector: ".field-error" })).toBeInTheDocument();
    expect(spy).not.toHaveBeenCalled();
  });

  it("mock end-to-end: submit → automatic run → verified recommendation → approval with audit", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    const { container } = render(<App api={api} />);
    fireEvent.click(screen.getByRole("button", { name: /submit simulated event/i }));
    expect(await screen.findByText(/Analysis started/)).toBeInTheDocument();
    // polling (2 s) reaches completed
    expect(await screen.findByText("Recommended", { selector: ".run-head .pill" }, { timeout: 7000 })).toBeInTheDocument();
    const rec = await screen.findByRole("region", { name: /^recommendation$/i });
    expect(rec).toHaveTextContent(/Verified ✓/);
    // the result page shows results, not run metrics or internal ids
    const runId = (await api.listDisruptions()).items[0].run_id;
    expect(container.textContent).not.toContain(runId);
    expect(screen.queryByText(/grafana|jaeger|tokens|latency|thread|llm calls|est\. cost/i)).toBeNull();
    // provenance is still stated: simulated events, real timetable, synthetic passengers
    expect(container.querySelector("footer")).toHaveTextContent(/Simulated disruption events.*real GTFS timetable.*synthetic passenger numbers/);
    // supporting detail lives in the collapsed Details section
    const details = container.querySelector("details.details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    fireEvent.click(within(details).getByText("Details"));
    expect(within(details).getByRole("region", { name: /strategy comparison/i })).toBeInTheDocument();
    expect(within(details).getByRole("region", { name: /independent verification/i })).toHaveTextContent("PASS");
    fireEvent.change(screen.getByLabelText("Operator id"), { target: { value: "dispatcher-1" } });
    fireEvent.click(screen.getByRole("button", { name: /approve recommendation/i }));
    const audit = await screen.findByRole("table", { name: /audit history/i }, { timeout: 4000 });
    expect(within(audit).getByText("approved")).toBeInTheDocument();
    expect(screen.getByText(/✓ Approved by dispatcher-1/)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("button", { name: /approve recommendation/i })).toBeNull());
  }, 15000);
});

describe("MockApiClient contract behaviour", () => {
  const ev = { event_id: "e1", source: "simulator" as const, service_date: "2027-01-07", origin: "Peine",
    destination: "Wolfsburg", departure_time: "07:23", kind: "cancellation" as const };

  it("is idempotent per event_id and rejects a different payload with 409", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    const a = await api.createDisruption(ev);
    const b = await api.createDisruption(ev);
    expect(b.id).toBe(a.id);
    expect((await api.listDisruptions()).total).toBe(1);
    await expect(api.createDisruption({ ...ev, origin: "Lehrte" })).rejects.toMatchObject({ status: 409, code: "DUPLICATE_EVENT_CONFLICT" });
  });

  it("escalates a cancellation; approve is refused, reject is recorded", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    const d = await api.createDisruption(ev);
    await expect(api.getRunResult(d.run_id)).rejects.toMatchObject({ code: "INVALID_STATE_TRANSITION" });
    await api.getRun(d.run_id);
    const run = await api.getRun(d.run_id);
    expect(run).toMatchObject({ status: "completed", final_status: "ESCALATED_HUMAN_REVIEW", approval_state: "pending" });
    expect((await api.getRunResult(d.run_id)).recommendation).toBeNull();
    await expect(api.approveRun(d.run_id, { operator: "op" })).rejects.toMatchObject({ status: 409 });
    const dec = await api.rejectRun(d.run_id, { operator: "op" });
    expect(dec.note).toBe("Decision recorded only. No railway operation was executed.");
    await expect(api.rejectRun(d.run_id, { operator: "op" })).rejects.toMatchObject({ code: "INVALID_STATE_TRANSITION" });
  });

  it("asks for clarification on an unknown station and resumes the same run", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    const d = await api.createDisruption({ ...ev, event_id: "e2", kind: "delay", delay_min: 30, destination: "Wolfsberg" });
    await api.getRun(d.run_id);
    expect((await api.getRun(d.run_id)).final_status).toBe("NEEDS_CLARIFICATION");
    expect((await api.getRunResult(d.run_id)).clarification?.question).toMatch(/Wolfsberg/);
    const resumed = await api.resumeRun(d.run_id, { answer: "Wolfsburg Hbf" });
    expect(resumed).toMatchObject({ status: "queued", attempt: 2 });
    await api.getRun(d.run_id);
    expect((await api.getRun(d.run_id)).final_status).toBe("RECOMMENDED");
  });

  it("returns 422 VALIDATION_ERROR for an invalid payload", async () => {
    const api = new MockApiClient({ delayMs: 0, seed: false });
    await expect(api.createDisruption({ ...ev, delay_min: 10 })).rejects.toMatchObject({ status: 422, code: "VALIDATION_ERROR" });
  });
});
