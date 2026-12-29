# NeatJoy Worker

The [Worker](src/worker.py) polls PostgreSQL for Tickets ready for initialisation, execution, resumption or closure. It starts immediately and runs until you press Ctrl+C or send SIGTERM. Shutdown wakes an idle Worker or lets the active recovery transaction or Job finish before stopping.

## Polling and dispatch

Each sweep has two passes. Both follow all discovery pages, including empty pages with a continuation cursor.

1. [Recovery](src/services/job_recovery.py) checks expired JobAttempts, due Step retries and reconciliation requests. Each repair commits or rolls back independently.
2. [Normal discovery](../../docs/spec.md#claim-and-continuation) starts from the beginning and can pick up a repaired Ticket immediately. [TicketFlowManager](src/managers/ticket_flow_manager.py) rechecks progress and handles initialisation and closure. [TicketFlow](src/flows/ticket_flow.py) can run several Jobs in order. [JobFlowManager](src/managers/job_flow_manager.py) owns each claim and lease.

A failure on one Ticket leaves unrelated Tickets eligible. Recovery never invokes business handlers. A delayed retry waits for a sweep at or after its `not_before` time.

**Handler registration is still pending.** The default Worker can release expired ownership, initialise new Tickets and close Tickets with a confirmed outcome. It leaves Jobs unclaimed until production handlers are registered. An interrupted Step with a retry policy goes on manual hold if its handler is missing or unsafe to replay. Pass a populated `HandlerRegistry` and any additional input resolvers to [build_worker](src/app.py) when wiring business operations. The State resolver is included. Discovery skips Jobs with missing handlers or input resolvers for remaining Steps.

The [Worker configuration](src/config.py) accepts two positive integers for polling.

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `WORKER_POLL_INTERVAL_SECONDS` | 30 | Seconds to wait after each sweep or discovery error |
| `WORKER_POLL_BATCH_SIZE` | 50 | Maximum Tickets inspected per page |

## Reconciliation Tickets

For local setup, apply the [application migrations](../../infra/local/README.md) first. From the repository root, run this once in PowerShell with the database running.

```powershell
Get-Content -Raw infra/local/reconciliation.sql | docker compose -f infra/local/docker-compose.yml exec -T supabase-db psql -U postgres -d postgres -v ON_ERROR_STOP=1
```

The [setup script](../../infra/local/reconciliation.sql) adds a versioned `reconciliation` Ticket type with one Job pinned to a Workflow. It leaves existing type versions alone. If the active type is missing, the Worker preserves the original block and retries the request on later sweeps.

The Worker requests one investigation for each due `reconcile` block. The normal pass can initialise it in the same sweep. The Job stays unclaimed until a `reconcile_step` handler is registered. The handler receives `ticket_progress` with the investigation Ticket ID. Completing that Ticket leaves the original Ticket blocked until a separate operation verifies and applies the finding.

Set `WORKER_RECONCILIATION_MAX_ATTEMPTS=0` to disable automatic requests. New interruptions requiring reconciliation then go to manual review. An authorised owner can request an investigation through [TicketService.create_reconciliation_ticket](../../packages/backend_core/services/ticket_service.py).

## JobAttempt lease settings

For Docker Compose, set these variables in `services/worker/.env` using the [example](.env.example). For direct Python runs, set them in the shell environment. Restart the Worker to apply changes.

| Environment variable | Default in seconds | Purpose |
| --- | ---: | --- |
| `WORKER_LEASE_DURATION_SECONDS` | 60 | Lease duration for the initial claim and every renewal |
| `WORKER_RENEWAL_INTERVAL_SECONDS` | 15 | Time between renewal starts |
| `WORKER_DATABASE_TIMEOUT_SECONDS` | 5 | Lock and statement timeouts for lease renewal and recovery transactions |
| `WORKER_LIFECYCLE_TIMEOUT_SECONDS` | 10 | Maximum wait for heartbeat startup or shutdown |

All four values must be positive whole seconds. The lease duration must exceed the renewal interval plus the database timeout. With the default interval and database timeout, the shortest valid lease is 21 seconds.

## Run locally

Use Python 3.13 to match the [Docker image](Dockerfile). Run these commands from the repository root.

Apply the [local migrations](../../infra/local/README.md#apply-application-migrations) before polling. For direct Python runs, set `DATABASE_URL` to `postgresql+psycopg://neatjoy_app:<runtime-password>@127.0.0.1:55322/postgres`. Use `LOCAL_SUPABASE_APP_PASSWORD` from the ignored `infra/local/.env` file.

### Windows PowerShell

Use UTF-8 so redirected CrewAI logs can display status symbols.

```powershell
cd services/worker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path ../../packages).Path + ';' + (Resolve-Path src).Path
$env:PYTHONIOENCODING = 'utf-8'
.\.venv\Scripts\python.exe -m src.app
```

### macOS or Linux

```sh
cd services/worker
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=../../packages:src .venv/bin/python -m src.app
```

## Run with Docker Compose

With Docker running and the [local credentials](../../infra/local/README.md) configured, build and run the `worker` service from the repository root. Compose supplies `DATABASE_URL` and removes the Worker container after the run.

```sh
docker compose -f infra/local/docker-compose.yml run --build --rm worker
```

## Run once

Append `--once` for one recovery pass followed by one normal Ticket pass. The command exits with code `1` on a discovery, recovery or execution error, a new manual hold, a missing reconciliation Ticket type, or a Job that fails or needs recovery. A successful reconciliation request, scheduled delays, existing manual holds, stale candidates, business waits and declines count as success.

```sh
docker compose -f infra/local/docker-compose.yml run --build --rm worker python -m src.app --once
```

Use `python -m src.app --check-config` to validate Worker settings without connecting to PostgreSQL or requiring an OpenAI key. Invalid settings exit with code `1` and name the affected variables.

## Run the full Worker test suite

The concurrency tests commit data across independent connections. With `NEATJOY_RUN_CONCURRENCY_TESTS=1`, pytest starts a temporary PostgreSQL cluster on loopback, applies the NeatJoy migrations, runs database tests as `neatjoy_app` and removes the cluster afterwards. This preserves immutable State history in the development database.

Run as a non-root user with the Worker environment active and PostgreSQL server tools (`initdb` and `pg_ctl`) on `PATH`. From the repository root in PowerShell, run

```powershell
python -m pip install pytest -r migrations/database/requirements.txt
$env:PYTHONPATH = (Resolve-Path packages).Path + ';' + (Resolve-Path services/worker/src).Path
$env:NEATJOY_RUN_CONCURRENCY_TESTS = '1'
python -m pytest -q services/worker/src/tests
```

Without this opt-in, pytest skips the concurrency tests and uses the local Supabase application connection for rollback-isolated database tests.
