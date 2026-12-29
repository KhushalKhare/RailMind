# RailMind — Operations guide

Companion to the root README. Commands assume execution from the repository root on Windows.

## Dataset administration

```bash
.venv/Scripts/python -m railmind.ingest ingest data/raw/gtfs/latest.zip
.venv/Scripts/python -m railmind.ingest list
.venv/Scripts/python -m railmind.ingest activate <dataset_id>
```

The original project documentation estimates full ingestion at 40–50 seconds. Repeated ingestion returns `already_ingested`. The list command marks the active version with `*`.

## Testing

```bash
.venv/Scripts/python -m pytest -m "not regression"
.venv/Scripts/python -m pytest -m regression
```

Integration and regression tests drop and recreate schemas in `railmind_test`. Golden tests use the main database in read-only mode. The `groq` marker identifies live API tests.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\quality_gate.ps1
```

The offline gate includes deterministic, fault/adversarial and architecture-comparison evaluations. Logs: `logs/quality_gate/<timestamp>/`.

## Benchmarking

```bash
.venv/Scripts/python scripts/eval/run_golden.py
.venv/Scripts/python -I scripts/eval/build_golden_v2.py
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V1 --split all
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V2 --track F,R --split all
.venv/Scripts/python scripts/eval/run_benchmark.py --arch V2 --track S,N --split dev --trials 1 --max-usd 0.60
.venv/Scripts/python scripts/eval/report.py <execution_ids...>
```

The S,N pilot uses paid inference. Reports: `docs/EVALUATION.md` and `docs/FAILURE_ANALYSIS.md`. Agent run logs: `logs/agent_runs.jsonl` (no secrets or message contents).

## Monitoring

```powershell
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 up
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 verify
powershell -ExecutionPolicy Bypass -File scripts\monitoring.ps1 down
```

Metrics persist cumulatively in `data/metrics/store`. Set `RAILMIND_METRICS_DIR=off` to disable collection. Exporter: http://127.0.0.1:9464/metrics. Grafana provisions the RailMind agent dashboard.

Regenerate the dashboard after changes:

```bash
.venv/Scripts/python scripts/monitoring/build_dashboard.py
```

Monitoring lifecycle commands do not modify PostgreSQL or its data.

## Stack lifecycle

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 up
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 verify
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 demo
powershell -ExecutionPolicy Bypass -File scripts\stack.ps1 down
```

Startup creates an API-key secret, backs up the database before pending migrations, builds and starts services, and waits for health checks. Shutdown preserves PostgreSQL, volumes and data. The demo uses a mocked policy and exits non-zero on failure.

### Restart behaviour and remote access

Services use `restart: unless-stopped`. Enable Docker Desktop → Settings → General → Start Docker Desktop when you sign in. The stack starts after Windows sign-in, not at power-on. Manually stopped services remain stopped until started again.

Services bind to localhost. For authorized remote access, configure Windows OpenSSH Server and use an SSH tunnel:

```bash
ssh -L 8080:127.0.0.1:8080 <user>@<this-pc>
```

## Continuous deployment

CI runs tests, frontend build and secret scanning, then publishes commit-tagged images to GHCR:

- `ghcr.io/khushalkhare/railmind-api`
- `ghcr.io/khushalkhare/railmind-frontend`

The production promotion job moves the `stable` tag to the approved commit. Optional required reviewers can be configured in GitHub's production environment.

### Local setup

Make both packages public or authenticate using `docker login ghcr.io` with a token scoped to `read:packages`.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 install
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 check
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 status
powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 uninstall
```

The scheduled task runs as the current user without storing a password. It checks every five minutes and at sign-in, skipping when Docker is unavailable or the stack is stopped.

For a new release, it pulls images, creates a database backup, applies migrations, recreates API and frontend services, and verifies deployment. Failed verification restores previous application images. Migrations are not undone; backups are retained (last five pre-deployment dumps).

- Backups: `data/backups/railmind_pre_deploy_*.dump`
- Deployment log: `logs/deploy/deploy.log`
- Deployment state: `data/deploy/state.json`

To use a local checkout instead of the deployed release, uninstall the scheduled task before running `stack.ps1 up -Local`; otherwise the task may restore the stable release.
