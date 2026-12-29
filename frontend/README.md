# RailMind frontend (React + TypeScript + MapLibre)

This is the operations dashboard for RailMind's disruption decision support. Through it an operator can:

- submit a SIMULATED disruption event;
- watch the agent run, with status updates polled every 2 s;
- inspect affected connections, strategies A/B/C, the recommended route on a map and the independent verification;
- record an approval or rejection.

A decision is recorded only. No railway operation is ever executed.

## Data provenance shown in the UI

| Badge | Meaning |
|---|---|
| REAL | Pinned GTFS timetable data: stops, coordinates, scheduled times. |
| DERIVED | Computed deterministically from REAL data: connections, journeys, checks. |
| SYNTHETIC | Passenger numbers. The dataset has no demand data. |
| SIMULATED | Disruption events and strategy outcomes, including the "passenger-hours saved". |

## Modes

- **Real (default).** The typed client in `src/api/client.ts` calls the relative `/api/v1` path.
  - The browser never holds the API key.
  - Dev: the Vite proxy adds `X-API-Key` from the Node-side `RAILMIND_API_KEY`.
  - Container: nginx adds `X-API-Key` the same way.
- **Mock.** Set `VITE_API_MODE=mock`, or run `npm run dev:mock`, which uses `.env.mock`.
  - The app uses the in-memory `MockApiClient` in `src/api/mock.ts` and shows a yellow **MOCK DATA** banner.
  - Station coordinates are REAL GTFS. All times and figures are illustrative placeholders.
  - Scenarios:
    - Peine → Wolfsburg delay gives RECOMMENDED.
    - Any cancellation gives ESCALATED_HUMAN_REVIEW.
    - An unknown station (e.g. "Wolfsberg") gives NEEDS_CLARIFICATION, and resume then completes the run.

Browser-visible settings are all `VITE_*` and end up in the bundle, so never put secrets in them:

| Variable | Default |
|---|---|
| `VITE_API_MODE` | `real` (or `mock`) |
| `VITE_GRAFANA_URL` | `http://127.0.0.1:3000/d/railmind-agent` |
| `VITE_JAEGER_URL` | `http://127.0.0.1:16686`; trace links go to `<url>/trace/<trace_id>` |
| `VITE_MAP_STYLE_URL` | empty: offline background-only style. Set it to add a basemap. |

## Windows PowerShell

```powershell
cd frontend
npm ci
# Mock mode, no backend needed:
npm run dev:mock                     # http://127.0.0.1:5173
# Real mode against the API on 127.0.0.1:8000 (the key stays in the Node process):
$env:RAILMIND_API_KEY = "<same key as the API>"
npm run dev
# Checks
npm test
npx tsc --noEmit
npm run build
npm audit --omit=dev
```

`RAILMIND_API_TARGET` overrides the proxy target. The default is `http://127.0.0.1:8000`.

## Container

The `Dockerfile` is multi-stage:

1. Build stage: pinned `node:22-alpine` (Node 22.24.0), `npm ci`, `npm run build`.
2. Runtime stage: pinned `nginx:1.29-alpine`.

The runtime container:

- runs as the unprivileged `nginx` user (uid 101) and listens on **8080**;
- serves the SPA and proxies `/api/` to `http://api:8000/api/`, adding `X-API-Key: ${RAILMIND_API_KEY}`;
- renders that header at container start from `nginx/default.conf.template` via the image's envsubst step;
- refuses to start if `RAILMIND_API_KEY` is unset;
- sends security headers (CSP, nosniff, frame deny, no-referrer);
- exposes `GET /healthz` for the health check.

Because nginx resolves `api` at startup, the compose service needs `depends_on: api`. Build arguments `VITE_*` (above) can override the bundled URLs.

## Layout

| Path | Contents |
|---|---|
| `src/api/types.ts` | Contract types |
| `src/api/client.ts` | HTTP client and `ApiError` (error envelope) |
| `src/api/mock.ts` | Labelled mock |
| `src/api/index.ts` | Mode selection |
| `src/validation.ts` | Client-side copy of the Pydantic input rules (the server stays authoritative) |
| `src/useRunPolling.ts` | 2 s polling while queued/running |
| `src/approval.ts` | Approval state machine |
| `src/components/` | Form, history, run detail, result tables, map, approval/audit, clarification |
| `src/test/` | vitest + Testing Library (jsdom); `maplibre-gl` is mocked, so no WebGL is needed |
