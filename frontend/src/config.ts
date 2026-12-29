const env = import.meta.env;
const trimSlash = (s: string) => s.replace(/\/+$/, "");

export const GRAFANA_URL: string = env.VITE_GRAFANA_URL || "http://127.0.0.1:3000/d/railmind-agent";
export const JAEGER_URL: string = trimSlash(env.VITE_JAEGER_URL || "http://127.0.0.1:16686");
export const MAP_STYLE_URL: string = env.VITE_MAP_STYLE_URL || "";
export const POLL_INTERVAL_MS = 2000;

export function jaegerTraceUrl(traceId: string): string {
  return `${JAEGER_URL}/trace/${encodeURIComponent(traceId)}`;
}
