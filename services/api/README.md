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

After generating the [local credentials](../../infra/local/README.md), run this command from the repository root to build and start the API and its database and Auth dependencies.

```sh
docker compose -f infra/local/docker-compose.yml up --build --detach api
```

## Guest sessions

Flask registers [GuestSessionService](../../packages/backend_core/services/guest_session_service.py) when `DATABASE_URL` is set. Guest access expires **24 hours after the last activity** by default. PostgreSQL checks the deadline and records the new activity time and expiry together.

| Request | Behaviour |
| --- | --- |
| `POST /guest-session` | Start a session or renew the current one. A missing, invalid, expired or revoked cookie starts a separate session with no previous history. |
| `DELETE /guest-session` | Revoke guest access and clear the cookie. Repeating this request is safe. |

Both requests take no body and return `204` on success. Cross-site browser requests return `403`. An unavailable database returns `503`. The [Flask resource](src/resources/guest_session.py) sends the token only in a host-only, HttpOnly, SameSite=Lax cookie. The database stores its SHA-256 digest.

Call `POST` in response to guest activity, never on a background timer. For an operation on existing history, use `require_guest(token)` to obtain the active guest session ID and scope access to that session. An invalid token cannot renew a session or grant access to its conversations.

| Environment variable | Default |
| --- | --- |
| `GUEST_SESSION_IDLE_TIMEOUT_SECONDS` | `86400` (24 hours). Must be a positive integer. |
| `GUEST_SESSION_COOKIE_SECURE` | `true` for HTTPS and the `__Host-neatjoy_guest` cookie. Local Compose uses `false` for loopback HTTP and the `neatjoy_guest` cookie. |

## Supabase Auth

Compose configures the [SupabaseAuthClient](src/clients/supabase_auth_client.py) in `app.extensions["supabase_auth_client"]`. Its `verify_token()` method takes the raw access token, checks it with Supabase Auth and returns the verified user ID, email, assurance level and sign-in methods. The caller is responsible for NeatJoy permissions.

When the database and Auth are configured, Flask registers [AuthenticationService](../../packages/backend_core/services/authentication_service.py) in `app.extensions["authentication_service"]`. Each call verifies the raw access token before opening a database session.

| Method | Required sign-in | Result |
| --- | --- | --- |
| `complete_customer_sign_in(token, name=..., guest_token=...)` | Email OTP | Returns `Customer.id`. A new customer needs a name. |
| `require_customer(token)` | Email OTP | Returns an existing `Customer.id` without creating a profile. |
| `require_business_owner(token)` | Password and TOTP at `aal2` | Returns the active `BusinessOwner.id` for the verified Auth user. |

Use the returned ID in backend operations. Each operation still checks access to the requested record.

For sign-in from Joy, pass the opaque guest token when available. The service matches its SHA-256 digest to an unexpired, unrevoked guest session. It transfers all open and closed conversations from that session to the verified customer, preserving each status and message. Customer creation, transfer and guest session revocation commit together.

An absent, unknown, expired or revoked guest token allows normal customer sign-in without transferring any history. A retry cannot transfer the same conversations again.

| Environment variable | Host-run API |
| --- | --- |
| `SUPABASE_URL` | Use `http://127.0.0.1:55321` for local development. |
| `SUPABASE_ANON_KEY` | Use `LOCAL_SUPABASE_ANON_KEY` from `infra/local/.env`. Keep the service role key and JWT signing secret out of Flask. |
| `SUPABASE_JWT_ISSUER` | Defaults to `SUPABASE_URL` followed by `/auth/v1`. Compose sets the public issuer separately because containers connect through the internal gateway. |
| `SUPABASE_AUTH_TIMEOUT_SECONDS` | Optional positive integer. Defaults to 5. |

The standalone health endpoints can run with all Auth settings unset. A partial URL and key configuration fails at startup. Use a separate API virtual environment because the Worker pins a different Pydantic version.

To run the API tests from `services/api`, activate the API environment and set `PYTHONPATH` as above. The tests use a mock Auth server.

```sh
python -m pip install pytest
python -m pytest -q tests
```

## Conversations

With a database configured, Flask registers [ConversationService](../../packages/backend_core/services/conversation_service.py) in `app.extensions["conversation_service"]`. Pass exactly one verified owner per call. Use `customer_id` from `require_customer()` or `guest_session_id` from `require_guest()`. Never take an owner ID from the request body.

| Operation | Behaviour |
| --- | --- |
| `create_conversation()` | Opens a conversation for the verified owner. |
| `list_conversations()` | Lists that owner's conversations, newest first, with `limit` and `offset`. |
| `submit_message()` | Saves guest or customer text with a required `client_message_key` and optional `reply_to_message_id`. An exact retry returns the original message. |
| `get_history()` | Returns the conversation and visible messages in sequence order. Use `after_sequence` and `limit` to read subsequent pages. |
| `close_conversation()` | Keeps the history readable and prevents new messages. Repeating closure is safe. |

Each operation uses its own transaction and returns [conversation results](../../packages/backend_core/schemas/conversation.py). Message submission stores the text without invoking Joy.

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
