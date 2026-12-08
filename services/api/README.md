# NeatJoy API

`GET /health` checks that the Flask API is running. The endpoint works as a standalone service.

## Run locally

Use Python 3.15 to match the [Docker image](Dockerfile). Python 3.13 also works for the current API. Run the commands from the repository root.

### Windows PowerShell

```powershell
cd services/api
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m flask --app src.app:app --no-debug run --host 127.0.0.1 --port 8000
```

### macOS or Linux

```sh
cd services/api
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m flask --app src.app:app --no-debug run --host 127.0.0.1 --port 8000
```

## Run in Docker

With Docker running, build and start the container from the repository root. All workflows use port 8000, so run one at a time.

```sh
docker build --pull --tag neatjoy-api:local services/api
docker run --rm --publish 127.0.0.1:8000:8000 neatjoy-api:local
```

## Run with Docker Compose

From the repository root, use the [local Compose file](../../infra/local/docker-compose.yml) to build and start the `api` service in the background.

```sh
docker compose -f infra/local/docker-compose.yml up --build --detach api
```

## Verify `/health`

Once the API is running, make the request with `curl` (`curl.exe` in Windows PowerShell). Use a second terminal if the server is running in the foreground.

```sh
curl -i http://127.0.0.1:8000/health
```

The response should be HTTP `200 OK` with the following JSON body.

```json
{"service":"API Service","status":"ok"}
```

## Stop the API

Press Ctrl+C in the server terminal to stop the local Flask server or standalone Docker container. To stop the Compose `api` service, run this from the repository root.

```sh
docker compose -f infra/local/docker-compose.yml stop api
```
