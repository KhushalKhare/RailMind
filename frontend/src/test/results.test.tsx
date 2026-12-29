import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AffectedTable, RecommendationPanel, StrategyTable, VerificationPanel } from "../components/ResultTables";
import { ErrorBox } from "../components/ErrorBox";
import { ApiError } from "../api/client";

describe("provenance labels", () => {
  it("labels strategy outcomes SIMULATED and SYNTHETIC", () => {
    render(<StrategyTable recommended="B" strategies={[
      { strategy: "A", name: "no intervention", applicable: true, total_passenger_hours: 210.8, rank: 2 },
      { strategy: "B", name: "rerouting", applicable: true, total_passenger_hours: 133.3, improvement_vs_A_passenger_hours: 77.5, rank: 1 },
      { strategy: "C", name: "hold", applicable: false, reason: "not applicable" },
    ]} />);
    const panel = screen.getByRole("region", { name: /strategy comparison/i });
    expect(panel).toHaveTextContent(/Simulated outcomes with synthetic passenger numbers/);
    expect(panel).toHaveTextContent("77.5");
    expect(panel).toHaveTextContent("not applicable");
  });

  it("labels saved passenger-hours as SIMULATED with SYNTHETIC demand, never as real savings", () => {
    render(<RecommendationPanel rec={{
      strategy: "B", name: "rerouting",
      journey: { departure: "07:38", arrival: "08:43", legs: [{ trip_id: "t1", line: "RE60", from: "Peine", to: "Wolfsburg Hbf", dep: "07:38", arr: "08:43" }] },
      passenger_hours_saved_vs_A: 77.5, verification: { verdict: "PASS", checks_passed: 22, checks_total: 22 },
    }} />);
    const panel = screen.getByRole("region", { name: /recommendation/i });
    expect(screen.getByTestId("ph-saved")).toHaveTextContent("77.5");
    expect(panel).toHaveTextContent(/simulated with synthetic passenger numbers, not real savings/);
    expect(panel).toHaveTextContent("08:43");
    expect(panel).toHaveTextContent("Verified ✓ (22/22 checks)");
    expect(panel).not.toHaveTextContent("t1");          // trip ids are not shown in the result card
  });

  it("shows Not verified when verification did not pass", () => {
    render(<RecommendationPanel rec={{
      strategy: "B", name: "rerouting", journey: { departure: "07:38", arrival: "08:43", legs: [] },
      passenger_hours_saved_vs_A: null, verification: { verdict: "FAIL", checks_passed: 20, checks_total: 22 },
    }} />);
    expect(screen.getByRole("region", { name: /recommendation/i })).toHaveTextContent("Not verified (20/22 checks)");
    expect(screen.queryByText(/Verified ✓/)).toBeNull();
  });

  it("renders affected connections with columns from the keys present (robust to missing keys)", () => {
    render(<AffectedTable data={{ missed_connections_count: 2, items: [
      { station: "Braunschweig Hbf", connecting_line: "RB", hold_needed_min: 24 },
      { station: "Wolfsburg Hbf", planned_slack_min: 8 },
    ] }} />);
    const panel = screen.getByRole("region", { name: /affected connections/i });
    expect(within(panel).getByText("planned slack min")).toBeInTheDocument();
    expect(within(panel).getByText("hold needed min")).toBeInTheDocument();
    expect(within(panel).getAllByText("—").length).toBeGreaterThan(0);
    expect(panel).toHaveTextContent("2 missed");
  });

  it("lists verification checks", () => {
    render(<VerificationPanel ver={{ verdict: "FAIL", checks: [{ check: "feasible", verdict: "FAIL", detail: "none" }] }} />);
    expect(screen.getByText("feasible")).toBeInTheDocument();
  });

  it("ErrorBox shows code and message from the envelope", () => {
    render(<ErrorBox error={new ApiError(422, "VALIDATION_ERROR", "Request validation failed.", "r1",
      [{ loc: ["body", "delay_min"], msg: "required" }])} />);
    expect(screen.getByTestId("error-code")).toHaveTextContent("VALIDATION_ERROR");
    expect(screen.getByText(/body\.delay_min: required/)).toBeInTheDocument();
  });
});

describe("timetable strip", () => {
  it("lists departure and arrival rows, names a change station once and shows the line at each boarding", async () => {
    const { stripRows } = await import("../components/ResultTables");
    const rows = stripRows([
      { trip_id: "t1", line: "RE60", from: "Peine", to: "Braunschweig Hbf", dep: "07:53", arr: "08:05" },
      { trip_id: "t2", line: "RB47", from: "Braunschweig Hbf", to: "Wolfsburg Hbf", dep: "08:12", arr: "08:43" },
    ]);
    expect(rows).toEqual([
      { time: "07:53", station: "Peine", line: "RE60", change: false },
      { time: "08:05", station: "Braunschweig Hbf", line: null, change: true },
      { time: "08:12", station: null, line: "RB47", change: false },
      { time: "08:43", station: "Wolfsburg Hbf", line: null, change: false },
    ]);
  });
});
