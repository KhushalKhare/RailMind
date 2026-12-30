# Security

RailMind is decision support for **simulated** disruptions. It never executes railway operations: an approval records a decision only.

## Access
- **Network.** Every published port is bound to `127.0.0.1`: API 8000, frontend 8080, Postgres 5432, Grafana 3000, Prometheus 9090, exporter 9464 and Jaeger 16686/4318. Nothing is reachable from the LAN or the internet. For remote use, open an SSH tunnel to the host.
- **API.** Every `/api/v1` endpoint requires `X-API-Key`.
  - The key is 256-bit, generated into the git-ignored `secrets/` folder and compared in constant time.
  - A missing or wrong key gets 401.
  - `/health`, `/ready` and `/docs` are open and contain no data.
- **Frontend proxy.** nginx adds the API key server-side, and the browser never holds it. Anyone who can open port 8080 can therefore use the app, so keep 8080 local.
- **Database.**
  - Authentication is scram-sha-256. The password is in the git-ignored `.env` and is never printed or committed.
  - All SQL is parameterized.
  - Deployment backups are written to the git-ignored `data/backups/`.

## Input guardrails (deterministic, no LLM)
- **Schemas** (`src/railmind/api/schemas.py`):
  - unknown fields are rejected;
  - every field has a length limit, a pattern or an enum;
  - request bodies are capped at 16 KB.
- **Stations.** `origin` and `destination` must exist in the active timetable. Otherwise the API returns 422 before any run starts.
- **Free text** (`src/railmind/api/guardrails.py`):
  - All free text is NFKC-normalized. Control characters and invisible formatting characters (bidi overrides, zero-width characters) are refused.
  - Text that reaches the LLM (station names, the clarification answer) is refused when it reads as an instruction to the assistant, for example "ignore previous instructions", role tags or tool names.
  - The clarification answer is passed to the LLM delimited and labelled as data.
  - Comments are only stored and displayed (React escapes them), so they get the character check only.
- **Error responses** never echo the submitted input.

The phrase screen is a first filter, not the main defence. The main defences are structural:
- the agent acts only through deterministic tools;
- every recommendation is verified against the structured event and the timetable, never against LLM text;
- failures escalate to human review.

## Abuse limits
- **Run cap.** At most 20 runs can be queued or running (`RAILMIND_API_MAX_OPEN_RUNS`); beyond that the API returns 429 `TOO_MANY_RUNS`. This bounds LLM cost and queue growth.
- **Concurrency.** At most `RAILMIND_API_MAX_CONCURRENT_RUNS` runs execute at once (default 2).
- **Rate limit.** nginx allows each client 10 requests/s on `/api/`, with a burst of 40, and returns 429 beyond that.

## Reporting
Open a private security advisory on the GitHub repository. Do not open a public issue.
