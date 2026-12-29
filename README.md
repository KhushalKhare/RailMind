# RailMind

Railway disruption decision-support platform. **Current phase: 2. Versioned PostgreSQL storage and transactional GTFS ingestion.**

Pilot corridor: Hannover Hbf – Lehrte – Peine – Braunschweig Hbf – Wolfsburg Hbf (regional rail only).

## Setup (Windows, Git Bash; Docker Desktop running)

```bash
cp .env.example .env                 # then set your own POSTGRES_PASSWORD in all three places
docker compose up -d                 # PostgreSQL 17.6 on 127.0.0.1:5432, creates railmind + railmind_test
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -e ".[test]"
.venv/Scripts/python -m railmind.db.migrate
```

## Ingest a GTFS snapshot

```bash
.venv/Scripts/python -m railmind.ingest ingest data/raw/gtfs/latest.zip   # ~40-50 s; prints outcome + counts
.venv/Scripts/python -m railmind.ingest ingest data/raw/gtfs/latest.zip   # -> "already_ingested" (no-op)
.venv/Scripts/python -m railmind.ingest list                              # versions, * = active
.venv/Scripts/python -m railmind.ingest activate <dataset_id>             # switch active version
```

Example queries (parameterised, psycopg named style) are in [db/queries/](db/queries/):
- station departures;
- direct journeys;
- one-change connections.

## Tests

```bash
.venv/Scripts/python -m pytest -m "not regression"   # unit + integration (real corridor fixture), ~35 s
.venv/Scripts/python -m pytest -m regression         # full snapshot vs Phase 1 evidence, ~45 s
```

Integration and regression tests use the `railmind_test` database. They drop and recreate its schemas.

The complete offline quality gate runs all test suites plus the mocked evaluations (deterministic, fault/adversarial and the granular-vs-optimized architecture comparison). It makes no LLM calls (`GROQ_API_KEY` is blanked). Each step has a timeout, logs are redacted, and the gate exits non-zero on any FAIL or TIMEOUT:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\quality_gate.ps1     # logs: logs\quality_gate\<timestamp>\
```

## Monitoring (Prometheus and Grafana, local)

CLI agent runs accumulate metrics in `data/metrics/store` (persistent, cumulative; set `RAILMIND_METRICS_DIR=off` to disable). A long-running exporter serves the store to Prometheus, and Grafana shows the provisioned "RailMind agent" dashboard.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 up       # build, start, wait until healthy
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 verify   # health, promtool, targets, provisioning, PromQL
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 down     # stop; volumes and metrics are kept
```

- **Grafana:** http://127.0.0.1:3000, user `admin`. The password is in `monitoring\secrets\grafana_admin_password.txt`, generated on first `up` and git-ignored.
- **Prometheus:** http://127.0.0.1:9090
- **Exporter:** http://127.0.0.1:9464/metrics
- **Regenerate the dashboard** after changing it: `.venv/Scripts/python scripts/monitoring/build_dashboard.py`

Only the monitoring services are started or stopped; postgres and its data are never touched.

## Phase 3: disruption decision support

```bash
# deterministic baseline (no LLM)
.venv/Scripts/python -m railmind.cli --baseline --origin Peine --destination "Wolfsburg Hbf" --departure 07:23 --delay 30
# single agent (needs GROQ_API_KEY in .env); asks for clarification interactively
.venv/Scripts/python -m railmind.cli "A train from Peine is delayed by 30 minutes. Find a recovery strategy for passengers travelling to Wolfsburg."
# golden evaluation -> docs/EVALUATION.md (measured values only)
.venv/Scripts/python scripts/eval/run_golden.py
```

Test markers: `integration` (test DB), `golden` (main DB, full snapshot, read-only), `groq` (real API), `regression` (slow).
Run logs: `logs/agent_runs.jsonl` (no secrets, no message contents). Holding is a hypothetical simulation; nothing is executed on the railway.

## Phase 4: single-agent evaluation

```bash
.venv/Scripts/python -I scripts/eval/build_golden_v2.py                        # golden v2 via the independent oracle
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V1 --split all       # baseline (free)
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V2 --track F,R --split all          # mocked (free)
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V2 --track S,N --split dev --trials 1 --max-usd 0.60   # paid pilot
.venv/Scripts/python scripts/eval/report.py <execution ids...>                 # docs/EVALUATION.md, docs/FAILURE_ANALYSIS.md
```

## MVP: full local stack (PowerShell, Docker Desktop running)
```powershell
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 up      # API key secret, backup + migrate, build, start, wait healthy
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 verify  # health, auth, proxy, bundle, Jaeger, monitoring checks
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 demo    # end-to-end mocked demonstration (exit 1 on failure)
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 down    # stop app + monitoring; postgres, volumes and data kept
```
| Service | URL (localhost only) |
|---|---|
| Frontend (React + MapLibre, nginx) | http://127.0.0.1:8080 |
| API (FastAPI; needs `X-API-Key` from `secrets\railmind_api_key.txt`) | http://127.0.0.1:8000/docs |
| Grafana (admin password in `monitoring\secrets\grafana_admin_password.txt`) | http://127.0.0.1:3000 |
| Prometheus | http://127.0.0.1:9090 |
| Jaeger | http://127.0.0.1:16686 |

The API runs with `RAILMIND_LLM_MODE=mock`, a scripted offline policy, so it makes no paid LLM calls. Disruption events are **simulated**, and passenger figures are **synthetic** assumptions. An approval or rejection is recorded only; no railway operation is executed.
- `stack.ps1 up` backs up the database (`pg_dump -Fc` into `data/backups/`) before it applies any pending migration.
- It never stops or resets postgres.

### Keep it running on this PC (always on)
- All services use `restart: unless-stopped`. Docker brings them back after a reboot with the configuration they were created with, including the API key.
- Turn on Docker Desktop → Settings → General → **Start Docker Desktop when you sign in**. Without it nothing starts after a reboot until you open Docker Desktop. The stack starts after you sign in to Windows, not at power-on.
- `stack.ps1 down` stops the services, and stopped services stay stopped across reboots. Run `stack.ps1 up` to bring them back.
- Access is local only, at http://127.0.0.1:8080. To reach it from another machine, use an SSH tunnel to this PC (`ssh -L 8080:127.0.0.1:8080 <user>@<this-pc>`). That needs the Windows *OpenSSH Server* optional feature.
- To check after a reboot, run `stack.ps1 verify`.

### Continuous deployment (GitHub → this PC, pull-based)
GitHub never connects to this PC. Each step hands over to the next:
1. A push to `main` runs CI: tests, frontend build and secret scan.
2. If CI passes, CI publishes `ghcr.io/khushalkhare/railmind-api` and `railmind-frontend` tagged with the commit SHA.
3. The `promote` job, which runs in the `production` environment, moves the `stable` tag to that commit.
4. On this PC, a scheduled task checks for a new `stable` release every 5 minutes and when you sign in.

When it finds a new release, the scheduled task:
1. Pulls the new images.
2. Backs up the database to `data/backups/railmind_pre_deploy_*.dump` (the last 5 are kept).
3. Applies migrations with the new image.
4. Recreates only `api` and `frontend`.
5. Runs `stack.ps1 verify`. If that fails, it rolls back to the previous images.

Migrations are not undone by a rollback. They are additive, and the backup is kept.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 install    # register the task (current user, no password stored)
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 check      # run one cycle now
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 status     # deployed revision, task state, last log lines
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 uninstall
```
- **One-time setup.** The PC must be able to pull the images. Either:
  - make both packages public on GitHub (profile → Packages → package → Package settings → Change visibility); or
  - run `docker login ghcr.io` with a personal access token that has only `read:packages`.
- **Optional approval gate.** Add required reviewers to the `production` environment (repo → Settings → Environments). Each release then waits for your approval before it reaches this PC.
- **When it skips.** The task does nothing while Docker is not running or after `stack.ps1 down`.
- **`stack.ps1 up` keeps the deployed release.** To run your local checkout instead, use `stack.ps1 up -Local`. Run `deploy.ps1 uninstall` first, or the task puts the `stable` release back within 5 minutes.
- **Log:** `logs/deploy/deploy.log`. **State:** `data/deploy/state.json`.

The API contract is published as `docs/openapi.json` (also served at `/docs` on the running API). Frontend details: `frontend/README.md`.

## Data and licence
Timetable data: GTFS.DE and DELFI e.V. (https://www.delfi.de, https://gtfs.de), licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), provided without warranty of correctness or completeness.
`tests/fixtures/gtfs_corridor/` is a verbatim subset with its `attributions.txt` and `PROVENANCE.md`. The full snapshot
is not in this repository. Disruption events are simulated and passenger numbers are synthetic.

