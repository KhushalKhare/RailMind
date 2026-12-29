import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { RailMindApi, RunOut, RunResultOut } from "../api/types";
import { useRunPolling } from "../useRunPolling";
import { makeRun } from "./fixtures";

function fakeApi(sequence: RunOut[]) {
  let i = 0;
  const getRun = vi.fn(async () => sequence[Math.min(i++, sequence.length - 1)]);
  const getRunResult = vi.fn(async () => ({ run_id: "run-1", final_status: "RECOMMENDED" } as RunResultOut));
  return { api: { mode: "real", getRun, getRunResult } as unknown as RailMindApi, getRun, getRunResult };
}

describe("useRunPolling", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("polls every 2 s while queued/running and stops at a terminal state", async () => {
    const { api, getRun, getRunResult } = fakeApi([
      makeRun({ status: "queued", final_status: null, approval_state: "not_applicable" }),
      makeRun({ status: "running", final_status: null, approval_state: "not_applicable" }),
      makeRun({ status: "completed" }),
    ]);
    const { result } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(getRun).toHaveBeenCalledTimes(1);
    expect(result.current.run?.status).toBe("queued");
    expect(result.current.polling).toBe(true);

    await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
    expect(getRun).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(getRun).toHaveBeenCalledTimes(2);
    expect(result.current.run?.status).toBe("running");

    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(getRun).toHaveBeenCalledTimes(3);
    expect(result.current.run?.status).toBe("completed");
    expect(result.current.polling).toBe(false);
    expect(getRunResult).toHaveBeenCalledTimes(1);
    expect(result.current.result?.final_status).toBe("RECOMMENDED");

    await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
    expect(getRun).toHaveBeenCalledTimes(3);
  });

  it("stops polling on a failed run without requesting the result", async () => {
    const { api, getRun, getRunResult } = fakeApi([
      makeRun({ status: "running", final_status: null }),
      makeRun({ status: "failed", final_status: null, approval_state: "not_applicable",
        error: { code: "AGENT_ERROR", message: "sanitized" } }),
    ]);
    const { result } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(getRun).toHaveBeenCalledTimes(2);
    expect(getRunResult).not.toHaveBeenCalled();
    expect(result.current.run?.status).toBe("failed");
  });

  it("keeps polling after a transient error, showing it until the API answers", async () => {
    const { api, getRun } = fakeApi([makeRun({ status: "completed" })]);
    getRun.mockRejectedValueOnce(new ApiError(500, "INTERNAL", "x")).mockRejectedValueOnce(new ApiError(0, "NETWORK_ERROR", "x"));
    const { result } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(result.current.error?.status).toBe(500);
    expect(result.current.polling).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(getRun).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(3999); });
    expect(getRun).toHaveBeenCalledTimes(2);                       // the delay doubles
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(result.current.run?.status).toBe("completed");
    expect(result.current.error).toBeNull();
    expect(result.current.polling).toBe(false);
  });

  it("loads the result again after a transient error", async () => {
    const { api, getRunResult } = fakeApi([makeRun({ status: "completed" })]);
    getRunResult.mockRejectedValueOnce(new ApiError(503, "NOT_READY", "x"));
    const { result } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(getRunResult).toHaveBeenCalledTimes(2);
    expect(result.current.result?.final_status).toBe("RECOMMENDED");
    expect(result.current.error).toBeNull();
  });

  it("stops polling on a 4xx", async () => {
    const { api, getRun } = fakeApi([]);
    getRun.mockRejectedValue(new ApiError(404, "NOT_FOUND", "x"));
    const { result } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(getRun).toHaveBeenCalledTimes(1);
    expect(result.current.polling).toBe(false);
  });

  it("stops polling after unmount", async () => {
    const { api, getRun } = fakeApi([makeRun({ status: "running", final_status: null })]);
    const { unmount } = renderHook(() => useRunPolling(api, "run-1", 2000));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(getRun).toHaveBeenCalledTimes(1);
  });
});
