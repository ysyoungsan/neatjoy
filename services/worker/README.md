# NeatJoy Worker

The startup command validates [WorkerConfig](src/config.py) and exits. It runs without a database connection or OpenAI credentials. Job discovery and dispatch are separate from this check.

## Discover Jobs

Use [JobFlowManager](src/managers/job_flow_manager.py) to discover ready Jobs in pages. Each candidate in `page.candidates` can be passed to `manager.run_job(**candidate)` for a fresh claim. Follow the [pagination and resumption rules](../../docs/spec.md#claim-and-continuation), including when a page has no candidates. Discovery creates no Attempts or StepRuns.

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

When running Jobs against the [local database](../../infra/local/README.md), set `DATABASE_URL` to `postgresql+psycopg://neatjoy_app:<runtime-password>@127.0.0.1:55322/postgres`. Use `LOCAL_SUPABASE_APP_PASSWORD` from the ignored `infra/local/.env` file.

### Windows PowerShell

```powershell
cd services/worker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path ../../packages).Path
.\.venv\Scripts\python.exe -m src.app
```

### macOS or Linux

```sh
cd services/worker
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=../../packages .venv/bin/python -m src.app
```

## Run with Docker Compose

With Docker running and the [local credentials](../../infra/local/README.md) configured, build and run the `worker` service from the repository root. Compose supplies `DATABASE_URL` and removes the Worker container after the run.

```sh
docker compose -f infra/local/docker-compose.yml run --build --rm worker
```

## Verify the result

A successful run prints the following message and exits with code `0`.

```text
Worker configuration validated.
```

Invalid settings produce an error naming the affected variables and exit code `1`. Immediately after the Worker command returns, enter `$LASTEXITCODE` in PowerShell or `echo $?` in a macOS or Linux shell to see the exit code.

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
