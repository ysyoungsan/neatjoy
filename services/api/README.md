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

## Ticket events

[Set up the queues](../../infra/local/README.md#set-up-pgmq) before starting the API with database access. Docker runs `python -m src.app`. With `DATABASE_URL` set, this starts the [event consumer](src/services/ticket_events.py) alongside the HTTP server. The `flask run` commands above serve HTTP only. Importing the app or creating a test client leaves the queue alone.

Flask listens on `notify_to_api` and reads `pgmq_to_api` after connecting, reconnecting or receiving a signal. It also checks every 30 seconds for missed signals and retries. See the [messaging settings](../../infra/local/README.md#shared-messaging-settings).

Flask [checks the saved IDs](../../packages/backend_core/repositories/ticket_event.py) without reading Worker State. It emits the internal `ticket_updated` signal with the app as sender, a recipient and the original message. A subscriber can receive the same update again. It should refresh the current record and check access before showing it.

Flask deletes handled and stale events, archives invalid messages and leaves failed deliveries for retry. It acknowledges an event even when nobody is listening.

### Server-sent events

Flask provides two [authenticated streams](src/resources/ticket_events.py). [TicketEventService](src/services/ticket_event_service.py) delivers updates to each connected tab in the same Flask process. The Next.js connection is still planned.

| Request | Who can connect |
| --- | --- |
| `GET /events/customer` | An existing customer signed in with email OTP |
| `GET /events/owner` | An active business owner signed in with password and TOTP at `aal2` |

Send `Authorization: Bearer <access_token>` and `Accept: text/event-stream`. Leave the request body and query string empty. Flask chooses the recipient from the verified account. Guest cookies cannot open either stream.

A successful request returns `200 OK` and stays open. The first event asks the client to reload current data.

```text
event: sync
data: {"schema_version":1}

```

Each new connection checks access again. Reconnect with a valid token when the stream ends. Flask starts with a fresh `sync` even if the client supplies `Last-Event-ID`. Fetch current records through the usual authenticated endpoints.

Before streaming starts, errors use the standard JSON format. Expect `400` for a body or query parameters, `401` for missing, invalid or expired credentials, `403` for insufficient access, `406` for an incompatible `Accept` header and `503` if a required service is unavailable.

Each [Flask event](src/schemas.py) has an `event` line with its name and a `data` line with JSON. The [website contract](../web/lib/contracts/ticket-event.ts) expects `schema_version` to be `1` in every event.

| Event | Other JSON fields | Who should refresh |
| --- | --- | --- |
| `ticket_status_changed` | `ticket_id` | The customer linked to the Ticket |
| `approval_request` | `ticket_id`, `approval_id` | Active owners for an owner review, or the customer for a current Quote |
| `input_request` | `ticket_id`, `input_request_id` | The customer linked to the Ticket |
| `sync` | None | The recipient should reload their current lists and any open details |

After a new Approval decision commits, Flask sends `sync` to all tabs for the deciding customer or, for an owner review, to all active owners. A retry or failed decision sends nothing. The Worker receives `approval_decided` through `pgmq_to_worker`. A failed live update does not undo the saved decision.

If a tab falls behind and its queue fills, a single `sync` replaces the backlog. An idle connection gets a `: heartbeat` comment. The stream ends at the connection time limit or earlier if the access token expires. See the [local settings](../../infra/local/README.md#shared-messaging-settings).

## Joy settings

Joy is optional. For local Compose, set both `OPENAI_API_KEY` and `JOY_MODEL` in the existing `infra/local/.env`. See the [local template](../../infra/local/.env.example) and [setup guide](../../infra/local/README.md#local-settings). Run `docker compose up -d api` from `infra/local` after changes. For a host-run API, set the same variables in the server process environment. Keep the key out of browser code and Git.

Leave both values blank to run without Joy. Providing only one fails startup. Use a model that supports function calling and structured output through the Responses API. Flask registers the [SDK client](src/clients/joy_client.py) and [JoyAgent](src/agents/joy.py) as `joy_client` and `joy_agent` in `app.extensions` without making a model request.

Joy loads [instructions.md](src/agents/instructions.md) at startup. Its `reply` method receives a pending turn, the caller’s verified guest status and the booking tools. It sends recent text in order, including the current message once, and returns a validated [JoyReply](../../packages/backend_core/schemas/conversation.py) with text and one [website action](#joy-website-actions).

With Joy and the database configured, Flask registers [JoyService](src/services/joy_service.py) as `app.extensions["joy_service"]`. The [message endpoint](src/resources/conversation.py) uses it to commit the customer message, run Joy outside the transaction and save the reply. Without Joy, message submission returns `503` before saving anything. Creating, listing, reading and closing conversations remain available.

| Optional setting | Default | Meaning |
| --- | ---: | --- |
| `JOY_HISTORY_LIMIT` | 20 | Maximum number of recent messages sent to Joy, including the current message. |
| `JOY_BOOKING_HISTORY_PAGE_SIZE` | 5 | Submitted requests or issued quotes per lookup, from 1 to 100. |
| `JOY_TIMEOUT_SECONDS` | 30 | Time limit for the whole run in seconds. |
| `JOY_MAX_OUTPUT_TOKENS` | 1024 | Output token limit per model call. |
| `JOY_MAX_TURNS` | 8 | Maximum model calls per run, including the final reply. Minimum 2. |
| `JOY_MAX_RETRIES` | 0 | Automatic HTTP retries per OpenAI request. Zero disables retries. |
| `JOY_TRACING_DISABLED` | `true` | Set to `false` to enable SDK tracing. |
| `JOY_TRACE_INCLUDE_SENSITIVE_DATA` | `false` | Allow model and tool inputs and outputs in enabled traces. |
| `JOY_STORE` | `false` | Request OpenAI response storage for later retrieval. |

When Joy is enabled, Flask [validates these settings](src/config.py) at startup. Use a non-negative integer for retries, positive integers for the other limits and `true` or `false` for the switches. Keep sensitive tracing and response storage off for private conversations. Conversation retries use the original `client_message_key`.

### Joy booking tools

[JoyService](src/services/joy_service.py) binds the [booking tools](src/agents/tools/booking.py) to the verified visitor and conversation for one run. The four draft tools below share a snapshot of the published service, assessment and pricing rules, loaded on first use. Until all three are published, these tools return `unavailable`. General chat and history enquiries work independently of the current rules.

| Tool | Behaviour |
| --- | --- |
| `list_services` | Returns the published service descriptions, scope and offered frequencies. |
| `get_booking_progress` | Returns current selections, missing details and applicable unanswered questions. |
| `update_booking_draft` | Validates and stages explicit changes. The edits and reply save together. |
| `estimate_price` | Returns an indicative amount and currency for a complete, eligible draft that needs no owner review. |

Guests and customers can request estimates. A selected property supplies the postcode. Otherwise Joy uses a postcode the visitor supplied in recent messages. It is used for the estimate only. Property selection, registration and formal confirmation remain separate customer actions. The tools cannot create a Ticket or issue a Quote.

An estimate from a single message can take seven model calls when Joy checks services and progress, updates the draft in three stages as conditional questions appear, requests the estimate and replies. If the turn limit is reached, the message stays pending for retry with its original key.

Signed-in customers also get two read-only tools backed by [BookingHistoryService](../../packages/backend_core/services/booking_history_service.py). Guests receive a sign-in invitation for private enquiries.

| Tool | Behaviour |
| --- | --- |
| `get_booking_status` | Lists the customer's submitted requests for the configured booking Ticket type. Set `this_conversation_only` to search just this conversation or clear it to search across the account. |
| `get_quote_history` | Lists issued revisions for one request or the whole account. Returns saved amounts, scope, status and any recorded decision, including decisions awaiting Worker processing. |

Both tools start at offset zero and return the newest records first. Use `next_offset` for older records. Joy can match a request to its quotes by a temporary `booking_number` that lasts for one reply. Passing null searches all issued quotes. An unknown number returns `unknown_booking`. Flask keeps database IDs, street addresses and access notes out of the tool results.

Allow at least three model calls in `JOY_MAX_TURNS` for a request lookup followed by its quote history and a reply. [Ticket status and Quote history](#ticket-status-and-quote-history) describe the same records on the website. Quote acceptance alone does not confirm an appointment.

## Response format

Successful requests return the documented JSON object directly. `201` indicates a newly created conversation. A `204` response and all `HEAD` responses have no body. The [shared response handler](src/responses.py) sets `Cache-Control: no-store`.

Errors use the HTTP status and two JSON fields. Use `code` for client logic. The `error` field is a short description.

```json
{"code":"name_required","error":"Name required"}
```

| HTTP status | Code |
| --- | --- |
| 400 | `bad_request` or `name_required` |
| 401 | `unauthorized` |
| 403 | `forbidden` |
| 404 | `not_found` |
| 405 | `method_not_allowed` |
| 409 | `conflict` |
| 413 | `payload_too_large` |
| 415 | `unsupported_media_type` |
| 500 | `internal_server_error` |
| 503 | `service_unavailable` |

Routing errors use the same format. A `405` response includes an `Allow` header listing the supported methods.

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

Compose configures the [SupabaseAuthClient](src/clients/supabase_auth_client.py) in `app.extensions["supabase_auth_client"]`. Its `verify_token()` method takes the raw access token, checks it with Supabase Auth and returns the verified user ID, email, assurance level, sign-in methods and token expiry. The caller is responsible for NeatJoy permissions.

When the database and Auth are configured, Flask registers [AuthenticationService](../../packages/backend_core/services/authentication_service.py) in `app.extensions["authentication_service"]`. Each call verifies the raw access token before opening a database session.

| Method | Required sign-in | Result |
| --- | --- | --- |
| `complete_customer_sign_in(token, name=..., guest_token=...)` | Email OTP | Returns `Customer.id`. A new customer needs a name. |
| `require_customer(token)` | Email OTP | Returns an existing `Customer.id` without creating a profile. |
| `require_business_owner(token)` | Password and TOTP at `aal2` | Returns the active `BusinessOwner.id` for the verified Auth user. |

Use the returned ID in backend operations. Each operation still checks access to the requested record.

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

## Protecting Flask endpoints

Place one [Access decorator](src/access.py) directly below the Flask route decorator. The view receives the verified identity as a keyword argument. Reserve these argument names for the caller's identity and give record IDs in the URL distinct names.

| Decorator | Requirement | Argument |
| --- | --- | --- |
| `@Access.customer_required` | Email OTP and an existing customer | `customer_id` |
| `@Access.business_owner_required` | Password and TOTP at `aal2` and an active business owner | `business_owner_id` |
| `@Access.customer_stream_required` | Same checks as `customer_required` | `access` with the customer ID and token expiry |
| `@Access.business_owner_stream_required` | Same checks as `business_owner_required` | `access` with the owner ID and token expiry |
| `@Access.guest_or_customer_required` | An active guest session or a verified customer | Exactly one of `guest_session_id` or `customer_id` |

The [conversation routes](src/resources/conversation.py) accept the verified ID through `**owner` and pass it to the service. For a single role, declare a keyword-only parameter such as `*, customer_id: UUID`. The business operation still checks the caller's access to the requested record.

Each request checks credentials again. An explicit Authorization header takes precedence over a guest cookie even if verification fails. The decorators return `401` for missing or invalid credentials, `403` for insufficient permissions or cross-site browser requests, and `503` for unavailable authentication dependencies.

## Complete customer sign-in

After Supabase verifies the customer's email OTP, call [`POST /auth/customer/sign-in/complete`](src/resources/authentication.py) with `Authorization: Bearer <access_token>`. Send the existing guest cookie if available. The email and identity come from Supabase.

A new customer needs a name. Send `Content-Type: application/json` and a body of up to 4 KiB.

```json
{"name":"Alex"}
```

Returning customers can omit the body, send `{}` or set `name` to null. A supplied name must be a non-blank string. Existing profiles stay unchanged. The endpoint rejects extra fields and query parameters.

On success, Flask returns `200` with the NeatJoy customer ID.

```json
{"customer_id":"dcb77bf4-99ec-470b-a85a-5b2c1ba7ec47"}
```

Customer creation, transfer of all open and closed conversations from the active guest session, and guest revocation commit together. Messages and conversation status are preserved. Flask clears the guest cookie after success. A missing, unknown, expired or revoked cookie allows sign-in without transferring history. Retrying is safe. Continue sending the Supabase access token for customer requests.

On failure, Flask leaves the guest cookie intact.

| Status | Meaning |
| --- | --- |
| 400 | For `name_required`, ask for a name and retry. Other invalid requests return `bad_request`. |
| 401 / 403 | Missing or invalid bearer token, missing customer email OTP verification, or cross-site browser request. |
| 409 | The verified email is linked to a different customer identity. |
| 413 / 415 | Request too large or unsupported media type. |
| 503 | Authentication or database service unavailable. |

## Conversations

[ConversationService](../../packages/backend_core/services/conversation_service.py) scopes each operation to the verified owner. Guests first call `POST /guest-session` and send the resulting cookie. Successful guest requests refresh the cookie to the database expiry. Customers send `Authorization: Bearer <access_token>` after completing sign-in.

| Request | Success | Result |
| --- | --- | --- |
| `POST /conversations` | 201 | Open a conversation and return its summary. |
| `GET /conversations?limit=50&offset=0` | 200 | Return a `conversations` array of the caller's open and closed summaries, newest first. |
| `POST /conversations/{id}/messages` | 200 | Return both the saved customer message and Joy’s reply. |
| `GET /conversations/{id}/messages?after_sequence=0&limit=50` | 200 | Return `conversation` and `messages` in ascending sequence order. Only customer and assistant messages are visible. |
| `GET /conversations/{id}/properties?limit=50&offset=0` | 200 | List the signed-in customer's saved properties and the current selection. |
| `POST /conversations/{id}/properties` | 200 | Register a property and select it only if no property is selected. |
| `POST /conversations/{id}/properties/select` | 200 | Select or switch the booking property for an open conversation. |
| `GET /conversations/{id}/booking/review` | 200 | Review the signed-in customer's complete draft and selected property. |
| `POST /conversations/{id}/booking/confirm` | 200 | Submit the reviewed request or return its original Ticket ID on retry. |
| `POST /conversations/{id}/close` | 200 | Return the closed summary. Repeating closure is safe. History remains readable. |

Use the summary's `id` (UUID) in the path. A [summary](../../packages/backend_core/schemas/conversation.py) also includes `status` and `created_at`. Creating and closing accept an empty body or `{}`. The query values shown are defaults. Use a `limit` from 1 to 100 and a non-negative `offset` or `after_sequence`. For the next history page, send the last returned `sequence_no` as `after_sequence`.

Send messages as `application/json`. Both strings must contain non-whitespace characters. Generate a unique `client_message_key` of up to 150 characters per message within the conversation and reuse it for retries. The optional `reply_to_message_id` can be null or the UUID of a visible message in that conversation.

```json
{"text":"Can I get a quote for two bathrooms?","client_message_key":"request-1"}
```

The API chooses the owner and message role. Unknown fields and repeated query parameters are rejected.

On success, the response is a [ConversationTurn](../../packages/backend_core/schemas/conversation.py) with two message objects, `customer_message` and `assistant_message`. Each has the same format as a history entry. The assistant’s `reply_to_message_id` matches the customer message’s `id`. Display the text in `assistant_message.content_json.blocks` and use `assistant_message.content_json.action` for the optional website control.

After a timeout or `503`, retry the same conversation, key, text and reply target. An unanswered message resumes with the latest booking draft. A completed turn returns the saved pair without calling Joy again, even after closure. Simultaneous retries can both invoke Joy. Only the first successful reply and its booking edits are saved, in one transaction.

The server manages the draft and revision. If the booking changes while Joy prepares an edit, progress report or estimate, the API returns `409` and leaves the question unanswered. Refresh the conversation before retrying the original submission.

| Status | Meaning |
| --- | --- |
| 400 / 413 / 415 | Invalid request, body over 64 KiB, or unsupported media type. |
| 401 / 403 | Missing or invalid credentials, or access denied for a non-customer identity or cross-site browser request. |
| 404 | The conversation is missing or belongs to someone else. |
| 409 | The booking revision changed, the conversation is closed, an earlier message still needs a reply, the key conflicts with an earlier submission, or the reply target is unavailable. |
| 503 | A required service is unavailable or Joy could not produce a valid reply. |

### Joy website actions

Joy suggests one action. Flask validates it against the conversation owner. For the three customer actions, Flask supplies the booking revision **after** saving any edits from this reply. The model cannot supply the revision, IDs or navigation URLs.

| `action` | Visitor | Website behaviour |
| --- | --- | --- |
| `none` | Either | Display the text alone. |
| `request_sign_in` | Guest | Invite email verification. The guest can decline and continue chatting. |
| `select_property` | Customer | Offer the saved property picker. Offer registration if there are no saved properties. |
| `register_property` | Customer | Offer the address form. An existing selection is preserved. |
| `review_booking` | Customer | Offer to review a complete draft with an eligible selected property. Owner assessment may still be required. |

Example `assistant_message.content_json` for a customer ready to review

```json
{
  "blocks": [{"type": "text", "text": "Please review your request before submitting."}],
  "action": "review_booking",
  "booking_revision": 4
}
```

The [website action resolver](../web/lib/joy/website-action.ts) checks the latest reply in an open conversation against the current visitor and booking revision. Use the current property list for the revision and whether any saved properties exist. A replay retains the original action and revision. Hide outdated or invalid controls. Receiving an action never submits a form, creates a Ticket or confirms a booking.

### Booking property selection

All property endpoints require a customer bearer token. A guest cookie alone returns `401`. The list response includes `booking_revision`, `selected_customer_property_id` (initially null) and a `properties` array. Each entry contains the customer's `customer_property_id`, `street_address`, `suburb`, `region`, `postcode` and `country_code`. An empty list means the customer has no saved properties on that page.

To select an address, send its link ID and the revision from the list as JSON to `POST /conversations/{id}/properties/select`.

```json
{"customer_property_id":"6df3f0e4-2238-4933-b683-70ef91b0f919","booking_revision":1}
```

The response contains `selected_customer_property_id` and `booking_revision`. First selection preserves the full draft. Switching properties keeps the service, frequency, preferred date and time, and clears bathroom count, assessment answers and access notes. Each change increments the revision once. Reselecting the current property with the current revision leaves the draft and revision unchanged.

An inaccessible conversation or property link returns `404`. A closed conversation or stale revision returns `409`. Refresh the property list after a conflict or lost response and check the current selection before resubmitting.

### Property registration

Send the current revision and [property details](../../packages/backend_core/schemas/property.py) as JSON to `POST /conversations/{id}/properties` for the customer's open conversation.

```json
{
  "booking_revision": 0,
  "property": {
    "street_address": "Unit 2, 1 Example Street",
    "suburb": "Box Hill",
    "region": "NSW",
    "postcode": "2765",
    "role": "tenant"
  }
}
```

All fields shown are required. The postcode is a four-digit string. The optional `country_code` defaults to `AU`, the current service country. The database supplies the time zone. The `role` key describes the customer's relationship to the address, such as `tenant`, `owner` or `property_manager`. It grants no account permissions. Supply access notes separately in the booking draft.

The response includes the registered `customer_property_id`, the current `selected_customer_property_id` and `booking_revision`. An empty selection takes the registered link and the revision increases once. Otherwise the selection and revision stay unchanged. Registration always preserves the draft.

Repeated submissions with the current revision reuse a matching address and role for the same customer. Matching ignores case and extra whitespace. A different role at the same address or multiple existing matches return `409`. After a lost response or stale revision, refresh the property list before retrying. Registering an address alone does not establish service eligibility.

### Booking review and confirmation

Both endpoints require the customer's bearer token and work independently of Joy. Flask uses `BOOKING_TICKET_TYPE_KEY` (default `booking`) to select the active Ticket type. Publish the [three booking rules](../../docs/spec.md#booking-drafts-and-confirmation) and configure that Ticket type with the [quote Workflow](../../infra/local/workflows/prepare_quote.json) before accepting requests.

When a customer chooses `review_booking`, call `GET /conversations/{id}/booking/review` without a body or query. The [review](../../packages/backend_core/schemas/conversation.py) contains the booking revision, an opaque review key, the selected property, service and frequency names, bathroom count, assessment answers, their display labels and any preferences or access notes. Show the customer these details. If `owner_review_required` is true, explain that the owner will assess the request. Review creates no Ticket, Quote or appointment.

Only after the customer explicitly agrees, send the two values from that review to `POST /conversations/{id}/booking/confirm` as JSON. The [website contracts](../web/lib/joy/booking.ts) validate both responses and the confirmation body.

```json
{
  "booking_revision": 4,
  "review_key": "e5d2e0c67f53a43e5e89679a18147f6be5c017b0af1ebc90fe86d2a563f61019"
}
```

The response contains `ticket_id` (UUID). Show the request as submitted. The Worker handles owner review and formal quotes. The successful submission clears the draft and property selection, increments the revision once and leaves the conversation open. Retry an uncertain submission with the original body and conversation ID to recover the same receipt.

An inaccessible conversation returns `404`. A closed conversation, incomplete or unsupported request, stale review or changed rules returns `409` for a new submission. Refresh the details and get fresh consent. Unavailable booking rules or an inactive Ticket type return `503`. Failed submissions leave the draft intact.

## Ticket status and Quote history

Both read-only endpoints require a customer bearer token and return `Cache-Control: no-store`. Access follows the exact CustomerProperty link on the Ticket. Sharing a street address does not grant access. Omit the request body. Missing or invalid credentials return `401`, an incorrect role returns `403` and invalid query parameters return `400`.

### Ticket status

Use `GET /tickets/{ticket_id}/status` with the ID from the booking receipt and no query parameters. A missing or inaccessible Ticket returns `404`. The [response](../../packages/backend_core/schemas/ticket.py) includes `ticket_id`, `property`, `submitted_at`, `updated_at`, `status` and `closure_reason`.

| Status | Meaning |
| --- | --- |
| `submitted` | Flask committed the request. This API label applies until the Worker writes the first State. |
| `open` | The Worker initialised the Ticket. |
| `in_progress` | Execution has started. The Ticket may be waiting for a decision. |
| `closed` | The Worker committed closure. Read `closure_reason` for the outcome. |

`closure_reason` is null until closure, then `completed`, `declined`, `cancelled` or `unable_to_complete`. The latest State supplies the status and update time. Before initialisation both timestamps equal the submission time. Completing the current quote Workflow does not confirm an appointment.

### Quote history

`GET /quotes/history` lists issued revisions across the customer's properties, newest first. Use `GET /quotes/history?ticket_id={ticket_id}` to restrict results to one Ticket. The optional `limit` (1–100, default 50) and `offset` (default 0) follow the [pending lists](#pending-quotes-and-owner-reviews). An unknown or inaccessible Ticket returns an empty page.

The [history response](../../packages/backend_core/schemas/approval.py) contains `quotes` and `next_offset`. Each item includes the Ticket and Quote IDs, property, revision, saved scope, terms, total in minor units, currency, creation and expiry timestamps, and stored `status` (`offered`, `accepted`, `declined`, `expired` or `superseded`). Drafts are private. The [website contract](../web/lib/joy/booking.ts) validates both responses.

`decision` and `decided_at` are null until the customer responds. An `approved` or `declined` decision can appear while the Quote is still `offered`. The Worker applies the decision on its next eligible run. Only use [pending quotes](#pending-quotes-and-owner-reviews) to offer decision actions.

## Pending quotes and owner reviews

Send the signed-in user's Supabase bearer token. Both lists are read-only and return `200` with `Cache-Control: no-store`.

| Request | Response |
| --- | --- |
| `GET /quotes/pending` | `quotes` contains the signed-in customer's current offered Quotes. Each includes `quote_id`, `revision`, `scope`, `terms`, `total_minor`, `currency` and `expires_at`. Show the exact offer before asking for a decision. |
| `GET /owner-reviews/pending` | `reviews` contains booking requests awaiting review by an active business owner signed in with password and MFA. Each includes `service`, `frequency`, `bathroom_count`, `assessment` (or legacy `condition_flags`) and any supplied scheduling preferences or access notes. |

Each item includes `ticket_id`, `approval_id`, the linked `property`, `requested_at` and `approval_expires_at`. Times are ISO 8601 timestamps with a timezone. A null expiry means no deadline was set. Use the returned IDs for the [decision endpoints](#booking-decisions). See the [Pydantic](../../packages/backend_core/schemas/approval.py) and [Zod](../web/lib/joy/booking.ts) contracts.

After confirmation, use `GET /quotes/pending?ticket_id={ticket_id}` to check one receipt. Both endpoints accept an optional `ticket_id` UUID, `limit` (1–100, default 50) and `offset` (default 0). Send each parameter at most once and omit the body. Unrecognised parameters and invalid values return `400`. Guests receive `401` and the wrong role receives `403`.

Results are ordered by request time, oldest first, then Approval ID. Continue with `offset=next_offset` until `next_offset` is null. A page can be short if a stale request was filtered out. Refresh from the first page after a decision. Expired, superseded, blocked and answered requests are excluded. An inaccessible or unknown Ticket returns the same empty list as one with no pending request.

```json
{"quotes":[],"next_offset":null}
```

## Booking decisions

The [approval endpoints](src/resources/approval.py) record a decision on an existing Approval created by the Worker. Send the appropriate Supabase bearer token and use the UUIDs from the booking or quote under review.

| Request | Who can decide |
| --- | --- |
| `POST /tickets/{ticket_id}/owner-reviews/{approval_id}/decision` | An active business owner who signed in with password and MFA. The decision applies to the original booking request. |
| `POST /tickets/{ticket_id}/quotes/{quote_id}/approvals/{approval_id}/decision` | The signed-in customer linked to the Ticket through CustomerProperty. The decision applies to the exact Quote revision shown. |

Send `application/json` with only `decision`, either `approved` or `declined`. The body limit is 4 KiB. Both routes reject query parameters. Flask supplies the verified actor ID.

```json
{"decision":"approved"}
```

The first valid decision and an authorised retry of that same decision return `200` with the saved result. A retry preserves the original decision time.

```json
{"approval_id":"c93859d4-c793-4633-93f0-5e6b8b52c707","decision":"approved"}
```

The [Approval service](../../packages/backend_core/services/approval_service.py) writes only the decision and timestamp. The [Worker](../worker/README.md#recording-a-decision) resumes the waiting Step. Owner approval permits pricing under the pinned rules. Customer approval is still required before the Worker accepts the Quote.

| Status | Meaning |
| --- | --- |
| 400 / 413 / 415 | Invalid decision or request, oversized body, or unsupported media type. |
| 401 / 403 | Missing or invalid credentials, incorrect role, insufficient verification, or a cross-site browser request. |
| 404 | The Ticket is inaccessible or the Approval does not match the supplied target. |
| 409 | A different decision was recorded, or the request is stale, expired, blocked or superseded. |
| 503 | A required service is unavailable. |

## Verify the API

Once the API is running, make the request with `curl` (`curl.exe` in Windows PowerShell). Use a second terminal if the server is running in the foreground.

```sh
curl -i http://127.0.0.1:8000/health
curl -i http://127.0.0.1:8000/ready
```

`/health` returns HTTP `200 OK` with the following JSON body. `/ready` returns the same body when the PostgreSQL check succeeds. If the database is unconfigured or unreachable, `/ready` returns HTTP `503` with `{"code":"service_unavailable","error":"Service Unavailable"}`.

```json
{"service":"API Service","status":"ok"}
```

## Stop the API

Press Ctrl+C in the server terminal to stop the local Flask server or standalone Docker container. To stop the Compose `api` service, run this from the repository root.

```sh
docker compose -f infra/local/docker-compose.yml stop api
```
