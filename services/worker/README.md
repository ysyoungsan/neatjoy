# NeatJoy Worker

The [Worker](src/worker.py) listens for `ticket_ready` and reads the [execution queue](src/services/execution_queue.py) on startup, after reconnecting and when a notification arrives. One notification can cover several messages. The Worker also checks PostgreSQL periodically, even if the listener is offline. Press Ctrl+C or send SIGTERM to let the current Job or repair finish and stop the listener.

## Polling and dispatch

Between sweeps, a notification wakes the Worker to check only the queue. It commits each batch read before running any Jobs. A message identifies one Ticket. An Approval or InputRequest response must match the type and ID of the current wait. The Worker checks the saved response again when claiming the Job.

The Worker deletes handled and stale messages and archives invalid ones. If execution or acknowledgement fails, the message can be read again after the [visibility timeout](../../infra/local/README.md#shared-messaging-settings). Each delivery goes through the same eligibility and claim checks.

Each full sweep has three parts.

1. [Recovery](src/services/job_recovery.py) checks expired JobAttempts, due Step retries and reconciliation requests. Each repair commits or rolls back independently.
2. The Worker reads batches until the queue is empty or the polling interval has elapsed. It finishes the current batch before switching to discovery.
3. [Normal discovery](../../docs/spec.md#claim-and-continuation) checks all pages for remaining eligible work, including repaired Tickets. [TicketFlowManager](src/managers/ticket_flow_manager.py) rechecks progress and handles initialisation and closure. [TicketFlow](src/flows/ticket_flow.py) can run several Jobs in order. [JobFlowManager](src/managers/job_flow_manager.py) owns each claim and lease.

A failure on one Ticket leaves unrelated Tickets eligible. Recovery never invokes business handlers. A delayed retry waits for a sweep at or after its `not_before` time.

Both continuous polling and `--once` build one [handler registry](src/handlers/registration.py) at startup. Add each business operation to `HandlerRegistryFactory.registrations()` using the handler key from the pinned Workflow. Pass `handlers` to [WorkerFactory](src/app.py) to override the defaults. Discovery skips Jobs with missing handlers, missing resolvers or unsupported fixed input keys for remaining Steps.

The default registry includes the retry-safe [booking handlers](src/handlers/booking.py) `validate_request`, `request_owner_approval`, `generate_quote` and `request_quote_approval`. A Worker with an empty registry warns at startup and can still release expired ownership, initialise Tickets and close Tickets with a confirmed outcome. An interrupted Step with a retry policy goes on manual hold if its handler is missing or unsafe to replay.

The [Worker configuration](src/config.py) accepts two positive integers for polling.

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `WORKER_POLL_INTERVAL_SECONDS` | 30 | Seconds to wait after each sweep or discovery error |
| `WORKER_POLL_BATCH_SIZE` | 50 | Maximum Tickets inspected per page |

## Events for Flask

The Worker saves each [event](../../packages/backend_core/schemas/queue_message.py) in `ticket_events` in the same transaction as the change. PostgreSQL sends an empty `ticket_updated` notification on commit. If the transaction rolls back, neither the change nor the event is saved. The queue and channel names come from the [shared messaging settings](../../infra/local/README.md#shared-messaging-settings).

| Event | When it is sent | IDs in the message |
| --- | --- | --- |
| `ticket_status_changed` | The Ticket opens, enters progress or closes | `ticket_id` |
| `approval_request` | A new owner review or customer Quote approval is requested | `ticket_id`, `approval_id` |
| `input_request` | An input Step creates a new question | `ticket_id`, `input_request_id` |

Saving another State with the same Ticket status sends no status event. Reusing an existing Approval sends no new request. An input handler can call [StepRunRepository.request_input](../../packages/backend_core/repositories/step_run.py) in its own transaction with the current Ticket ID, StepRun ID, operation key and question. Repeating the same question for that StepRun returns its original ID. The booking Workflow currently uses Approvals only.

## Business handlers

After the StepRun start commits, the [executor](src/executors/step_executor.py) calls `handler(inputs, identity)` and expects a `StepResult`. The frozen [StepIdentity](src/schemas.py) carries `ticket_id`, `job_id`, `job_attempt_id`, `step_run_id`, `step_key` and `operation_key`. The Worker keeps the execution lease private.

Use the StepRun ID to link an Approval or InputRequest to the run that created it. Retries and resumptions get fresh Attempt and StepRun IDs while keeping the same operation key. Business services must enforce idempotency for the underlying operation.

Implement each handler as a callable class with `__call__(self, inputs, identity)`. Pass shared services to its constructor during registration. Give database services the session factory so each operation can open a short transaction and close it before waiting for external calls.

### Booking confirmation

Use [BookingService.confirm_booking](../../packages/backend_core/services/booking_service.py) in the caller's transaction with a `BookingDraft`, authenticated customer ID, CustomerProperty ID, backend-selected Ticket type and scoped request key. The service verifies ownership and records the exact active service, assessment and pricing revisions in the Ticket. Retrying the same request compares against the original selection, even after publication. The Worker creates Jobs and State through normal Ticket initialisation.

### Booking request validation

`validate_request` reads the [confirmed request](../../packages/backend_core/schemas/booking.py) from `ticket.booking_request`, the linked Property from `database.property` and all three confirmed rules from context. The handler checks completeness through [AssessmentService](../../packages/backend_core/services/assessment_service.py) and applies the service's eligibility policy. A coverage exclusion takes precedence over review flags. The handler writes no business data and produces no JobOutput.

| Completed outcome | Meaning |
| --- | --- |
| `valid` | The request qualifies for automatic quoting. |
| `unsupported_service` | The policy excludes the service or location. |
| `owner_review_required` | Coverage is unconfirmed or the request meets a review condition. |

The [draft prepare_quote Workflow](../../infra/local/workflows/prepare_quote.json) routes all three outcomes. Only `valid` goes directly to quoting. Malformed requests or rules reaching the handler produce a failed Step without a business outcome. The integration tests load the draft into disposable PostgreSQL. Worker startup leaves stored Workflows unchanged.

### Owner review

For `owner_review_required`, the `owner_review` Step runs `request_owner_approval` with `ticket.booking_request` and optional `output.owner_approval`. It creates a pending owner Approval targeting the original Ticket and returns `waiting` with the `owner_approval` reference. Retries reuse that request. A change to the booking request or CustomerProperty link invalidates the review.

For owner review, Flask can call `ApprovalService.record_owner_decision()` with the authenticated owner ID and a trusted `verify_owner(session, owner_id, ticket_id)` check. The customer's role at a property grants no business owner permissions. A decline ends the Job as `declined`. Approval lets the Worker attempt pricing under the pinned rules. The customer must still accept the exact Quote through the separate `approval` reference.

### Draft Quote generation

`generate_quote` uses the same request and three rule revisions. [PricingService](../../packages/backend_core/services/pricing_service.py) calculates a workload-based or fixed price. Missing rates or unresolved pricing factors fail the Step even after owner approval. The [Quote service](../../packages/backend_core/services/quote_service.py) checks the live StepRun, Ticket request, saved validation outcome, required owner decision and pinned rule IDs and content before writing. The scope includes the selected service, frequency, bathroom count, inclusions, exclusions and any estimated duration. Internal assessment answers and price calculations stay out of the offer. The Step publishes only the `quote` reference.

Revision 1 starts in `draft` with empty terms and no expiry. The Ticket ID and stable operation key determine its ID. If the Worker stops after the draft commits, a retry can reuse the identical draft and publish its reference. A conflicting draft, an issued offer or a later revision stops generation. The Workflow's recovery policy still controls whether the Worker may retry.

### Customer Quote approval

Declare `request_quote_approval` as an `approval` Step with required `output.quote` and `database.customer` inputs, optional `output.approval` and a required `approval` reference output. Route `approved` to the next Step or successful completion and `declined` to `$declined`.

The [Approval service](../../packages/backend_core/services/approval_service.py) marks the current Quote as `offered` and creates a pending customer Approval in one transaction. It copies any Quote expiry. The Step returns `waiting` with the Approval reference. A retry reuses the request and retains the original requesting StepRun.

For customer consent, Flask can call `ApprovalService.record_quote_decision()` with the customer ID from the authenticated session and the exact Quote ID shown to the customer. The service checks the Ticket's CustomerProperty link and the current offer. On resumption the Worker checks the decision against the same Quote revision and expiry, sets the Quote to `accepted` or `declined`, and reuses the saved reference. Customer notification is a separate operation.

### Recording a decision

Both operations require a Ticket ID, an Approval ID and either `approved` or `declined`. The backend supplies the verified identity. Each operation opens a short transaction, locks the Ticket and Approval, and records the first valid decision using PostgreSQL time. An authorised repeat of the same decision returns the saved result without changing its timestamp. A conflicting answer is rejected.

The service saves the decision and queues `approval_decided` in one transaction. If the Worker reads the message before the Step saves its wait, a later sweep finds the saved decision and resumes the eligible Job.

## Step inputs

The Worker builds the [input resolvers](src/services/input_registration.py) once at startup. Pass `input_resolvers` to `WorkerFactory` to replace individual sources. Each database read finishes before the business handler runs.

| Workflow source | Input key and value |
| --- | --- |
| `state` | `ticket_progress`, `job_progress` or `output_references` from the current State |
| `ticket` | `booking_request` returns the original request |
| `database` | `customer` or `property` through the Ticket's CustomerProperty |
| `context` | The named item in the Job's pinned context, reused within the Attempt |
| `output` | The State-selected value or a Ticket-scoped Quote, Approval, Appointment, Payment or InputRequest |
| `input_request` | The named field in the reserved response JSON |
| `approval` | `decision` from the reserved Approval |

Declare a response input as optional when its Step can run before a response exists. On resumption only the first Step receives the reserved response. Missing required inputs, unsupported references and file outputs without an authorised reader stop execution before the handler runs.

### Context versions

On the first claim, the Worker [saves one version per context key](../../packages/backend_core/repositories/job_context.py) across all Steps. Confirmed bookings use the three IDs in the Ticket, including retired revisions. Missing, mismatched or invalid references prevent discovery and claim. Other inputs use the active version, and missing required keys or ambiguous selections prevent the claim. The claim checks again under the Ticket lock and saves the selection with the JobAttempt and State. Workflows without context inputs need no JobContext.

To publish a rule change, insert a new version and deactivate the old one in the same transaction. The [database permissions](../../migrations/database/versions/c3be42f6a910_protect_pinned_job_context.py) let the app change `is_active` while protecting version contents and saved links. Retries and resumptions keep the original versions, even if they are now inactive. Optional keys absent at first claim stay absent for that Job.

For [prepare_quote](../../infra/local/workflows/prepare_quote.json), declare `service_rules`, `assessment_rules` and `pricing_rules` as required `context` inputs on both validation and pricing. The resolver copies the pinned JSON. The handlers validate it using the [combined booking contract](../../packages/backend_core/schemas/booking_rules.py). Older stored Workflows still use their original request and two rule formats. Let unclaimed legacy bookings pin their original rules before switching the active catalogue. The [integration tests](src/tests/test_booking_workflow.py) exercise publication before claim and during owner review.

## Reconciliation Tickets

For local setup, apply the [application migrations](../../infra/local/README.md) first. From the repository root, run this once in PowerShell with the database running.

```powershell
Get-Content -Raw infra/local/reconciliation.sql | docker compose -f infra/local/docker-compose.yml exec -T supabase-db psql -U postgres -d postgres -v ON_ERROR_STOP=1
```

The [setup script](../../infra/local/reconciliation.sql) adds a versioned `reconciliation` Ticket type with one Job pinned to a Workflow. It leaves existing type versions alone. If the active type is missing, the Worker preserves the original block and retries the request on later sweeps.

The normal pass can initialise the investigation Ticket (T2) in the same sweep. The [investigation Step](src/services/reconciliation.py) uses the interrupted Step's pinned handler key. Keep `reconcile_step` reserved for the Worker. For operations that support investigation, register a read-only probe and a separate verifier together. This example shows an entry for [HandlerRegistryFactory.registrations()](src/handlers/registration.py).

```python
payments = PaymentService(self.session_factory)
entry = HandlerRegistration(
    key="charge_customer",
    handler=ChargeCustomerHandler(payments),
    reconciliation_handler=payments.lookup_charge,
    verify_evidence=payments.verify_charge,
    retry_safe=False,
)
```

- `lookup_charge(inputs)` receives the [request IDs](../../packages/backend_core/schemas/reconciliation.py), original `request_json`, stable `operation_key`, `reconciliation_ticket_id` and `reconciliation_step_run_id`. It returns a `ReconciliationResult`. Record when the evidence was observed during this probe.
- `verify_charge(inputs, finding)` must independently verify the evidence reference, operation, request, business scope and full result against trusted records. Return `True` only for a proven result. A confirmed absence must also rule out a late charge. Both callbacks run outside database transactions. The example names stand for application code. No provider is configured by default.
- T2 records each finding or diagnostic in a private `reconciliation_result` JobOutput on its own StepRun. Verified completion publishes the original outputs, corrects State and releases the exact block in the same transaction. Verified absence requires the pinned retry policy, remaining retries, elapsed delay and a retry-safe handler. Normal polling resumes the original Ticket (T1).
- Inconclusive probes and technical failures can run again on T2. Unverified evidence, unsafe retries or exhausted limits leave T1 blocked and T2 waiting for review. An authorised owner can request an investigation through [TicketService.create_reconciliation_ticket](../../packages/backend_core/services/ticket_service.py).

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `WORKER_RECONCILIATION_MAX_ATTEMPTS` | 3 | Total investigation runs per T2. Zero disables automatic requests and allows one owner-initiated probe. |
| `WORKER_RECONCILIATION_DELAY_SECONDS` | 30 | Minimum time between probes, measured from the saved decision using PostgreSQL time. |

## JobAttempt lease settings

For Docker Compose, set these variables in the existing `infra/local/.env` using the [local template](../../infra/local/.env.example). Run `docker compose up -d worker` from `infra/local` to apply changes. For direct Python runs, set them in the shell environment.

| Environment variable | Default in seconds | Purpose |
| --- | ---: | --- |
| `WORKER_LEASE_DURATION_SECONDS` | 60 | Lease duration for the initial claim and every renewal |
| `WORKER_RENEWAL_INTERVAL_SECONDS` | 15 | Time between renewal starts |
| `WORKER_DATABASE_TIMEOUT_SECONDS` | 5 | Lock and statement timeouts for lease renewal and recovery transactions |
| `WORKER_LIFECYCLE_TIMEOUT_SECONDS` | 10 | Maximum wait for heartbeat startup or shutdown |

All four values must be positive whole seconds. The lease duration must exceed the renewal interval plus the database timeout. With the default interval and database timeout, the shortest valid lease is 21 seconds.

## Run locally

Use Python 3.13 to match the [Docker image](Dockerfile). Run these commands from the repository root.

Apply the [local migrations](../../infra/local/README.md#apply-application-migrations) and [set up PGMQ](../../infra/local/README.md#set-up-pgmq) before starting the Worker. For direct Python runs, set `DATABASE_URL` to `postgresql+psycopg://neatjoy_app:<runtime-password>@127.0.0.1:55322/postgres`. Use `LOCAL_SUPABASE_APP_PASSWORD` from the ignored `infra/local/.env` file.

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

Append `--once` for a single sweep including recovery, queued work and normal discovery. This mode starts no listener. The command exits with code `1` on a queue, discovery, recovery or execution error, a new manual hold, a missing reconciliation Ticket type, or a Job that fails or needs recovery. A successful reconciliation request, scheduled delays, existing manual holds, stale candidates, business waits and declines count as success.

```sh
docker compose -f infra/local/docker-compose.yml run --build --rm worker python -m src.app --once
```

Use `python -m src.app --check-config` to validate Worker settings without connecting to PostgreSQL or requiring an OpenAI key. Invalid settings exit with code `1` and name the affected variables.

## Run the full Worker test suite

The concurrency tests commit data across independent connections. With `NEATJOY_RUN_CONCURRENCY_TESTS=1`, pytest starts a temporary PostgreSQL database, applies the NeatJoy migrations and sets up the queues. Tests run as `neatjoy_app`. Pytest removes the database afterwards.

Use the Worker environment and Docker Desktop with the [local Supabase image](../../infra/local/docker-compose.yml) already downloaded. To include the [Flask booking journey](#verify-joy-through-ticket-closure), also set `NEATJOY_API_PYTHON`. From the repository root in PowerShell, run

```powershell
python -m pip install pytest -r migrations/database/requirements.txt
$env:PYTHONPATH = (Resolve-Path packages).Path + ';' + (Resolve-Path services/worker/src).Path
$env:NEATJOY_RUN_CONCURRENCY_TESTS = '1'
$env:NEATJOY_TEST_POSTGRES_IMAGE = docker compose -f infra/local/docker-compose.yml config --images supabase-db
if ($LASTEXITCODE -ne 0 -or !$env:NEATJOY_TEST_POSTGRES_IMAGE) { throw 'Could not find the Supabase image' }
python -m pytest -q services/worker/src/tests
```

Without this opt-in, pytest skips the concurrency and PGMQ tests. Rollback tests use local Supabase unless you select a test image.

### Test PGMQ setup

With the settings above, run just the queue and listener tests from the repository root.

```powershell
python -m pytest -q services/worker/src/tests/test_pgmq_integration.py services/worker/src/tests/test_execution_queue.py
```

Pytest starts a separate database on a random localhost port. It uses a temporary password, keeps the data in memory and removes the container afterwards. It does not use the running Supabase database or its volumes.

The [tests](src/tests/test_pgmq_integration.py) run the [setup command](../../migrations/database/setup_pgmq.py) as `postgres` and use the [shared PGMQ repository](../../packages/backend_core/repositories/pgmq.py) as `neatjoy_app`. They check both queues, custom names, repeated setup, permissions, rollback and redelivery. The same image setting works for the full Worker suite. If the selected image lacks PGMQ, the queue tests fail.

The caller controls the transaction. Send a message in the same transaction as the business change. The repository also sends an empty notification when that transaction commits. A rollback cancels both. Commit a read before processing the batch. Pass the delivery to `delete` or `archive` so the message ID stays paired with its queue. If a message fails validation, its delivery has `message=None`. The caller can archive it and process the rest of the batch.

The tests also run the [shared listener](../../packages/backend_core/notifications.py) on both channels and force a disconnect in the temporary database. The listener signals the consumer after it subscribes, after it reconnects and when a notification arrives. The consumer should clear the signal before reading and drain the queue until it is empty. One signal can cover several messages. Keep periodic checks for missed signals.

To use an installed PostgreSQL server, put `initdb` and `pg_ctl` on `PATH` and run `Remove-Item Env:NEATJOY_TEST_POSTGRES_IMAGE`. Keep `NEATJOY_RUN_CONCURRENCY_TESTS` set to `1`. If the server lacks PGMQ, pytest skips suites that need queues, including Ticket creation and Approval decisions.

### Verify Joy through Ticket closure

The [booking lifecycle tests](src/tests/test_booking_lifecycle.py) run the [Flask test client](../api/tests/booking_journey.py) in a separate Python environment because the two services pin different dependencies. Use the Worker test setup above and an [API environment](../api/README.md#run-locally) with pytest installed. From the repository root in PowerShell, adjust the API interpreter path if necessary.

```powershell
$env:NEATJOY_API_PYTHON = (Resolve-Path services/api/.venv/Scripts/python.exe).Path
$env:NEATJOY_RUN_CONCURRENCY_TESTS = '1'
$env:PYTHONPATH = (Resolve-Path packages).Path + ';' + (Resolve-Path services/worker/src).Path
python -m pytest -q services/worker/src/tests/test_booking_lifecycle.py -k joy_to_ticket_closure
```

Each case uses its own temporary PostgreSQL cluster and synthetic booking rules. The tests simulate model responses and verified identities. They run Joy's tools, guest transfer, property registration, review, confirmation and Worker polling. The Flask client discovers [pending quotes and owner reviews](../api/README.md#pending-quotes-and-owner-reviews) and submits decisions using the IDs in those responses. Independent database assertions check the exact offer and final Ticket State. The tests cover direct approval, approval after owner review and customer decline, including retries after closure. No live provider credentials are needed.

The client checks [Ticket status and Quote history](../api/README.md#ticket-status-and-quote-history) through both Flask and [Joy's enquiry tools](../api/README.md#joy-booking-tools) immediately after submission, while waiting, after the decision and after closure. The recorded customer decision becomes visible before the next Worker run updates the Quote.
