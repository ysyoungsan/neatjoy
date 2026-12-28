# NeatJoy Worker

The Worker runs one deterministic CrewAI startup Flow. It checks its PostgreSQL connection and exits. The check needs a database connection and runs without OpenAI credentials.

## Run locally

Use Python 3.13 to match the [Docker image](Dockerfile). Start the [local database](../../infra/local/README.md) and set `DATABASE_URL` to `postgresql+psycopg://neatjoy_app:<runtime-password>@127.0.0.1:55322/postgres`. Use `LOCAL_SUPABASE_APP_PASSWORD` from the ignored `infra/local/.env` file. Run these commands from the repository root.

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
Worker startup flow completed successfully. PostgreSQL connection verified.
```

If the database check fails, the Worker exits with code `1`. Immediately after the Worker command returns, enter `$LASTEXITCODE` in PowerShell or `echo $?` in a macOS or Linux shell to see the exit code.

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
