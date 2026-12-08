# NeatJoy Worker

The Worker runs one deterministic CrewAI startup Flow and exits. This check can run without a database or OpenAI credentials.

## Run locally

Use Python 3.13 to match the [Docker image](Dockerfile). Run these commands from the repository root.

### Windows PowerShell

```powershell
cd services/worker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m src.app
```

### macOS or Linux

```sh
cd services/worker
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m src.app
```

## Run with Docker Compose

With Docker running, build and run the `worker` service from the repository root using the [local Compose file](../../infra/local/docker-compose.yml). Compose removes the container after the run.

```sh
docker compose -f infra/local/docker-compose.yml run --build --rm worker
```

## Verify the result

A successful run prints the following message and exits with code `0`.

```text
Worker startup flow completed successfully.
```

Immediately after the Worker command returns, enter `$LASTEXITCODE` in PowerShell or `echo $?` in a macOS or Linux shell to see the exit code.
