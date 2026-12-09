# NeatJoy API

`GET /health` checks that the Flask API is running. `GET /ready` checks whether the API can run a query against PostgreSQL.

## Run locally

Use Python 3.13 to match the [Docker image](Dockerfile). Run the commands from the repository root.

### Windows PowerShell

```powershell
cd services/api
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path ../../packages).Path
.\.venv\Scripts\python.exe -m flask --app src.app:app --no-debug run --host 127.0.0.1 --port 8000
```

### macOS or Linux

```sh
cd services/api
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHONPATH=../../packages .venv/bin/python -m flask --app src.app:app --no-debug run --host 127.0.0.1 --port 8000
```

For a host-run API that needs database access, set `DATABASE_URL` in the process environment with the `postgresql+psycopg` dialect and the local PostgreSQL address `127.0.0.1:55322`. See the [local setup guide](../../infra/local/README.md).

## Run in Docker

With Docker running, build and start the container from the repository root. All workflows use port 8000, so run one at a time.

```sh
docker build --pull --tag neatjoy-api:local --file services/api/Dockerfile .
docker run --rm --publish 127.0.0.1:8000:8000 neatjoy-api:local
```

## Run with Docker Compose

After generating the [local credentials](../../infra/local/README.md), run this command from the repository root to build and start the API and its database dependencies.

```sh
docker compose -f infra/local/docker-compose.yml up --build --detach api
```

## Verify the API

Once the API is running, make the request with `curl` (`curl.exe` in Windows PowerShell). Use a second terminal if the server is running in the foreground.

```sh
curl -i http://127.0.0.1:8000/health
curl -i http://127.0.0.1:8000/ready
```

`/health` returns HTTP `200 OK` with the following JSON body. `/ready` returns the same body when the PostgreSQL check succeeds. If the database is unconfigured or unreachable, `/ready` returns HTTP `503 Service Unavailable` with `status` set to `unavailable`.

```json
{"service":"API Service","status":"ok"}
```

## Stop the API

Press Ctrl+C in the server terminal to stop the local Flask server or standalone Docker container. To stop the Compose `api` service, run this from the repository root.

```sh
docker compose -f infra/local/docker-compose.yml stop api
```
