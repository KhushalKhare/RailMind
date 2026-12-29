# RailMind

Decision support for railway disruptions on the corridor **Hannover Hbf – Lehrte – Peine – Braunschweig Hbf – Wolfsburg Hbf** (regional trains).

You report a delayed or cancelled train. RailMind finds the passengers who miss their connections and compares three recovery strategies on the real timetable. It then recommends one strategy, checks that recommendation independently, and waits for a human to approve or reject it. Nothing is ever executed on a railway: an approval records a decision, nothing more.

## Features

- Real timetable: a versioned GTFS snapshot in PostgreSQL. Ingestion is transactional, and re-ingesting the same snapshot does nothing.
- An agent (LangGraph) that uses deterministic railway tools. Every station, train, time and number comes from a tool, never from the model.
- Three strategies, simulated with SimPy:
  - **A**: no intervention;
  - **B**: rerouting;
  - **C**: holding a connection. This one is hypothetical: it is simulated only.
- Independent verification of every recommendation against the timetable and the submitted event. If verification fails, the run goes to human review.
- A clarification question when the request is ambiguous, for example two trains at a similar time.
- Human approval or rejection, with an audit trail.
- A web app with a timetable strip and a route map (offline, no map tiles).
- Monitoring with Prometheus, Grafana and Jaeger tracing.

## Architecture

```mermaid
flowchart LR
    U[Operator] --> FE[Web app<br/>React + MapLibre]
    FE -->|nginx adds API key| API[FastAPI]
    API --> Q[Run queue<br/>max 2 at once]
    Q --> AG[LangGraph agent]
    AG <--> T[Railway tools<br/>stations, trains,<br/>connections, routes]
    AG --> SIM[Strategy simulation<br/>A / B / C]
    SIM --> V{Verification}
    V -->|pass| R[Recommendation]
    V -->|fail| H[Human review]
    R --> D[Approve / reject<br/>recorded only]
    T --- DB[(PostgreSQL<br/>GTFS + runs)]
```

## Models

| Use | Model |
| --- | --- |
| Agent reasoning | `openai/gpt-oss-120b` on Groq |
| Web stack (default) | `mock`: a scripted offline policy, with no paid calls |

All calculations (connections, routes, passenger-hours) are deterministic Python. The model only decides which tool to call next.

## Tech Stack

- Python 3.12, FastAPI, Pydantic, LangGraph, SimPy
- PostgreSQL 17
- React, TypeScript, Vite, MapLibre, nginx
- Prometheus, Grafana, OpenTelemetry, Jaeger
- Docker Compose, GitHub Actions, ghcr.io

## Example

A run from `stack.ps1 demo`: the 07:23 RE60 from Peine to Wolfsburg is delayed by 30 minutes.

| Step | Result |
| --- | --- |
| Disrupted train | RE60, Peine 07:23 |
| Strategies compared | A, B, C |
| Recommended | **B, rerouting** |
| Verification | 22 of 22 checks passed |
| Saved vs A | 77.5 passenger-hours (simulated, synthetic demand) |
| Decision | waits for the operator |

## Run Locally

Needs Windows, Docker Desktop and Python 3.12.

```bash
cp .env.example .env                      # set your own POSTGRES_PASSWORD
docker compose up -d                      # PostgreSQL on 127.0.0.1:5432
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -e ".[test]"
.venv/Scripts/python -m railmind.db.migrate
.venv/Scripts/python -m railmind.ingest ingest data/raw/gtfs/latest.zip
```

Start the full stack:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 up       # build, migrate (with backup), start
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 verify   # health and security checks
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 demo     # end-to-end demo run
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 down     # stop; data is kept
```

| Service | URL (this PC only) |
| --- | --- |
| Web app | http://127.0.0.1:8080 |
| API docs | http://127.0.0.1:8000/docs |
| Grafana | http://127.0.0.1:3000 |
| Prometheus | http://127.0.0.1:9090 |
| Jaeger | http://127.0.0.1:16686 |

All ports are bound to `127.0.0.1`. To use RailMind from another machine, open an SSH tunnel. See [SECURITY.md](SECURITY.md).

## Tests

```powershell
powershell -ExecutionPolicy Bypass -File scripts\quality_gate.ps1   # all suites, no paid LLM calls
```

The gate covers unit, agent, database, API, QA and frontend tests, plus the mocked evaluations, and exits non-zero on any failure.

## Deployment

Each green build of `main` publishes images to ghcr.io and moves the `stable` tag to that commit. On the host PC, `scripts\deploy.ps1` checks for a new release every 5 minutes. When it finds one, it:

1. pulls the new images;
2. backs up the database;
3. applies migrations;
4. restarts the API and frontend;
5. runs the stack checks, and rolls back to the previous images if they fail.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 install   # every 5 min and at sign-in
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 status
```

## Data and Licence

Timetable data: GTFS.DE and DELFI e.V. (https://www.delfi.de, https://gtfs.de), licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). It is provided without warranty of correctness or completeness. `tests/fixtures/gtfs_corridor/` is a verbatim subset with its attribution file. The full snapshot is not in this repository.

| Data | Kind |
| --- | --- |
| Timetable | real |
| Disruptions | simulated |
| Passenger numbers | synthetic assumptions |
| Strategy results | derived (simulation) |

## Project Goal

The goal is to show how an LLM agent can support railway operators safely:
- the model picks the next tool;
- deterministic code does the railway calculations;
- an independent check guards every recommendation;
- a human makes the final decision.
