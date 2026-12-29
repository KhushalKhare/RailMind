import { HttpApiClient } from "./client";
import { MockApiClient } from "./mock";
import type { RailMindApi } from "./types";

/** VITE_API_MODE=mock selects the labelled in-memory mock; anything else (default) uses the real API. */
export function createApi(mode: string | undefined = import.meta.env.VITE_API_MODE): RailMindApi {
  return mode === "mock" ? new MockApiClient() : new HttpApiClient("/api/v1");
}
