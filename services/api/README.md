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

With Docker running, build and start the container from the repository root. Both workflows use port 8000, so stop the local server before starting the container.

```sh
docker build --pull --tag neatjoy-api:local services/api
docker run --rm --publish 127.0.0.1:8000:8000 neatjoy-api:local
```

## Verify `/health`

In a second terminal, make the request with `curl` (`curl.exe` in Windows PowerShell).

```sh
curl -i http://127.0.0.1:8000/health
```

The response should be HTTP `200 OK` with the following JSON body.

```json
{"service":"API Service","status":"ok"}
```

Press Ctrl+C in the server terminal to stop the local server or container.
