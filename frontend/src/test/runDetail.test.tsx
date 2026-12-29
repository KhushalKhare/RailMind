import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { DisruptionOut, RailMindApi, RunResultOut } from "../api/types";
import { RunDetail } from "../components/RunDetail";
import { makeRun } from "./fixtures";

vi.mock("../components/RouteMap", () => ({ RouteMap: () => null }));

it("shows the disruption that was analysed next to the submitted event", async () => {
  const run = makeRun({ status: "completed", final_status: "ESCALATED_HUMAN_REVIEW" });
  const result = {
    run_id: run.id, final_status: "ESCALATED_HUMAN_REVIEW", llm_mode: "mock", data_labels: {}, strategies: [],
    disruption: { kind: "delay", delay_min: 5, trip_id: "t1", line: "RE60", from_station: "Peine, Bahnhof", scheduled_departure: "07:23" },
    affected_connections: null, recommendation: null, verification: null,
    routes: { original: null, recommended: null, alternatives: [] }, clarification: null, message: null,
  } as RunResultOut;
  const api = { mode: "real", getRun: async () => run, getRunResult: async () => result } as unknown as RailMindApi;
  const disruption = {
    id: "d1", event_id: "e1", source: "operator", run_id: run.id,
    event: { service_date: "2027-01-07", origin: "Peine", destination: "Wolfsburg", departure_time: "07:23", line: "RE60", kind: "delay", delay_min: 30 },
  } as unknown as DisruptionOut;
  render(<RunDetail api={api} disruption={disruption} />);
  const line = await screen.findByTestId("analysed");
  expect(line).toHaveTextContent("Analysed: RE60 from Peine, Bahnhof at 07:23, +5 min");
  expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("+30 min");
});
