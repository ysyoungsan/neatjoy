# NeatJoy Worker

The [Worker](src/worker.py) polls PostgreSQL for Tickets ready for initialisation, execution, resumption or closure. It starts immediately and runs until you press Ctrl+C or send SIGTERM. Shutdown wakes an idle Worker or lets the active Job finish without starting another Job.

## Polling and dispatch

Each sweep follows every [discovery page](../../docs/spec.md#claim-and-continuation), including empty pages with a continuation cursor. The Worker sends each Ticket ID to [TicketFlowManager.run_ticket](src/managers/ticket_flow_manager.py). The manager rechecks current progress, initialises a new Ticket and commits any eligible closure. [TicketFlow](src/flows/ticket_flow.py) can run several Jobs in order during the same sweep. [JobFlowManager](src/managers/job_flow_manager.py) owns each Job's claim and lease. A failure or recovery request stops that Ticket and the Worker continues with other Tickets.

**Handler registration is still pending.** The default Worker can initialise new Tickets and close Tickets with a confirmed outcome. It leaves Jobs unclaimed until production handlers are registered. Pass a populated `HandlerRegistry` and any additional input resolvers to [build_worker](src/app.py) when wiring business operations. The State resolver is included. Discovery skips Jobs with missing handlers or input resolvers for remaining Steps.

The [Worker configuration](src/config.py) accepts two positive integers for polling.

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `WORKER_POLL_INTERVAL_SECONDS` | 30 | Seconds to wait after each sweep or discovery error |
| `WORKER_POLL_BATCH_SIZE` | 50 | Maximum Tickets inspected per page |

## JobAttempt lease settings

For Docker Compose, set these variables in `services/worker/.env` using the [example](.env.example). For direct Python runs, set them in the shell environment. Restart the Worker to apply changes.

| Environment variable | Default in seconds | Purpose |
| --- | ---: | --- |
| `WORKER_LEASE_DURATION_SECONDS` | 60 | Lease duration for the initial claim and every renewal |
| `WORKER_RENEWAL_INTERVAL_SECONDS` | 15 | Time between renewal starts |
| `WORKER_DATABASE_TIMEOUT_SECONDS` | 5 | Lock and statement timeouts for each renewal transaction |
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

Append `--once` for one complete Ticket sweep. It exits with code `1` for a discovery or execution error, a failed Job or a Job requiring recovery. An empty sweep and the `closed`, `waiting` and `no_work` dispositions count as success. A business decline closes the Ticket successfully.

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
