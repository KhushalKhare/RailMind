import { describe, expect, it } from "vitest";
import { suggestEventId, validateAnswer, validateApproval, validateEventForm, type EventForm } from "../validation";

const ok: EventForm = {
  event_id: "sim-2027-01-07-peine-0723", source: "simulator", service_date: "2027-01-07", origin: "Peine",
  destination: "Wolfsburg", departure_time: "07:23", line: "RE60", kind: "delay", delay_min: "30",
};

describe("validateEventForm", () => {
  it("accepts the reference Peine–Wolfsburg delay and builds a contract payload", () => {
    const { errors, value } = validateEventForm(ok);
    expect(errors).toEqual({});
    expect(value).toEqual({ ...ok, delay_min: 30 });
  });

  it("requires delay_min for a delay and enforces 1..240", () => {
    expect(validateEventForm({ ...ok, delay_min: "" }).errors.delay_min).toMatch(/Required/);
    expect(validateEventForm({ ...ok, delay_min: "0" }).errors.delay_min).toBeDefined();
    expect(validateEventForm({ ...ok, delay_min: "241" }).errors.delay_min).toBeDefined();
    expect(validateEventForm({ ...ok, delay_min: "2.5" }).errors.delay_min).toBeDefined();
    expect(validateEventForm({ ...ok, delay_min: "240" }).value?.delay_min).toBe(240);
  });

  it("forbids delay_min for a cancellation and omits it from the payload", () => {
    expect(validateEventForm({ ...ok, kind: "cancellation" }).errors.delay_min).toMatch(/empty/);
    const { value } = validateEventForm({ ...ok, kind: "cancellation", delay_min: "" });
    expect(value).not.toBeNull();
    expect(value && "delay_min" in value).toBe(false);
  });

  it("validates event_id, times, dates, stations and line", () => {
    expect(validateEventForm({ ...ok, event_id: "" }).errors.event_id).toBeDefined();
    expect(validateEventForm({ ...ok, event_id: "bad id!" }).errors.event_id).toBeDefined();
    expect(validateEventForm({ ...ok, event_id: "x".repeat(65) }).errors.event_id).toBeDefined();
    expect(validateEventForm({ ...ok, departure_time: "7:23" }).errors.departure_time).toBeDefined();
    expect(validateEventForm({ ...ok, departure_time: "48:00" }).errors.departure_time).toBeDefined();
    expect(validateEventForm({ ...ok, departure_time: "25:10" }).errors.departure_time).toBeUndefined();
    expect(validateEventForm({ ...ok, service_date: "2027-02-30" }).errors.service_date).toBeDefined();
    expect(validateEventForm({ ...ok, origin: "" }).errors.origin).toBeDefined();
    expect(validateEventForm({ ...ok, origin: "Peine<script>" }).errors.origin).toBeDefined();
    expect(validateEventForm({ ...ok, origin: "a".repeat(81) }).errors.origin).toBeDefined();
    expect(validateEventForm({ ...ok, origin: "Braunschweig Hbf (Süd)" }).errors.origin).toBeUndefined();
    expect(validateEventForm({ ...ok, line: "RE-60" }).errors.line).toBeDefined();
    expect(validateEventForm({ ...ok, line: "" }).value && "line" in validateEventForm({ ...ok, line: "" }).value!).toBe(false);
    expect(validateEventForm({ ...ok, source: "sensor" }).errors.source).toBeDefined();
    expect(validateEventForm({ ...ok, kind: "strike" }).errors.kind).toBeDefined();
  });

  it("trims whitespace", () => {
    expect(validateEventForm({ ...ok, origin: "  Peine " }).value?.origin).toBe("Peine");
  });
});

describe("approval and resume validation", () => {
  it("validates operator id and comment length", () => {
    expect(validateApproval("", "").error).toMatch(/required/);
    expect(validateApproval("disp<1>", "").error).toBeDefined();
    expect(validateApproval("dispatcher-1", "x".repeat(501)).error).toBeDefined();
    expect(validateApproval("dispatcher-1", "").value).toEqual({ operator: "dispatcher-1" });
    expect(validateApproval("dispatcher-1", " ok ").value).toEqual({ operator: "dispatcher-1", comment: "ok" });
  });
  it("validates the clarification answer", () => {
    expect(validateAnswer(" ")).not.toBeNull();
    expect(validateAnswer("x".repeat(501))).not.toBeNull();
    expect(validateAnswer("Wolfsburg Hbf")).toBeNull();
  });
  it("suggests a contract-valid event id", () => {
    const id = suggestEventId("2027-01-07", "Braunschweig Hbf", "07:23", () => 0.5);
    expect(id).toMatch(/^[A-Za-z0-9._:-]{1,64}$/);
    expect(id.startsWith("sim-2027-01-07-braunschweig-hbf-0723-")).toBe(true);
  });
});
