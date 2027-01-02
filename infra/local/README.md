# Local development

This Docker Compose project runs Supabase alongside the Flask API and Worker. Supabase provides PostgreSQL 17, Storage, Studio, Auth, and Mailpit. Flask is NeatJoy’s business API. [Alembic](../../migrations/database/) owns NeatJoy’s application schema. The Supabase database image and its initialisation scripts create the platform-managed objects.

## Start Supabase

Start Docker with Linux containers and Docker Compose v2, and make sure Python 3 is available. From the repository root, run the following commands.

```sh
cd infra/local
python init-supabase-env.py
docker compose up -d --wait supabase-studio supabase-mail
```

The Python script uses [the local template](.env.example) to create the Git-ignored `infra/local/.env` and generate Supabase credentials. Rerunning it preserves existing values and adds missing application database role passwords. Compose starts the dependencies and pulls the pinned images on the first run.

## Local settings

Keep local Supabase, Flask, Joy and Worker settings in `infra/local/.env`. When upgrading an existing installation, keep its generated credentials and copy any custom settings from the old API or Worker files. Use the [template](.env.example) for optional overrides. Leave settings commented to use application defaults.

Set `OPENAI_API_KEY` and `JOY_MODEL` together to enable Joy. The [Compose file](docker-compose.yml) passes the shared key to Flask and the Worker, and passes each service only its own settings. Shell variables take precedence, so clear stale overrides if a value differs from the file.

After editing, run `docker compose config --quiet` to validate without printing credentials, then `docker compose up -d api` or `docker compose up -d worker` to apply changes to the affected service. Set production values separately in Railway.

### Shared messaging settings

Flask and the Worker check the [same settings](../../packages/backend_core/config.py) at startup. [Set up PGMQ](#set-up-pgmq) before creating Tickets or recording Approval decisions. Each new Ticket or decision and its message commit together. A retry of the same request returns the original result without sending another message.

The [shared repository](../../packages/backend_core/repositories/pgmq.py) sends an empty notification on commit. The [listener](../../packages/backend_core/notifications.py) uses a separate database connection. The Worker listens on `notify_to_worker` and reads `pgmq_to_worker` on startup, after reconnecting and when notified. It also checks periodically for missed work.

The Worker writes [Ticket status changes and new requests](../../services/worker/README.md#events-for-flask) to `pgmq_to_api` and signals `notify_to_api`. [Flask](../../services/api/README.md#ticket-events) checks the queue on startup, after reconnecting, when notified and at regular intervals.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PGMQ_EXECUTION_QUEUE` | `pgmq_to_worker` | Messages for the Worker |
| `PGMQ_EVENTS_QUEUE` | `pgmq_to_api` | Updates for Flask |
| `TICKET_READY_CHANNEL` | `notify_to_worker` | Wake the Worker |
| `TICKET_UPDATED_CHANNEL` | `notify_to_api` | Wake Flask |
| `PGMQ_BATCH_SIZE` | `1` | Messages to read at a time |
| `PGMQ_VISIBILITY_TIMEOUT_SECONDS` | `60` | How long a message stays hidden after a read |
| `LISTEN_RECONNECT_DELAY_SECONDS` | `5` | How long to wait before reconnecting a listener |
| `LISTEN_DATABASE_URL` | Unset | Optional direct or session-mode connection to the same database |
| `API_EVENT_POLL_INTERVAL_SECONDS` | `30` | How often Flask checks for missed events and retries |
| `API_EVENT_DATABASE_TIMEOUT_SECONDS` | `5` | Time limit for each database statement in the Flask consumer |
| `SSE_HEARTBEAT_SECONDS` | `15` | How long an idle Flask stream waits before sending a heartbeat |
| `SSE_CONNECTION_TIMEOUT_SECONDS` | `300` | Maximum lifetime of a stream before reconnecting |
| `SSE_QUEUE_SIZE` | `50` | Pending events per tab before Flask replaces the backlog with a refresh request |

The three [SSE settings](../../services/api/README.md#server-sent-events) apply to Flask only. Use positive whole numbers and keep the heartbeat interval shorter than the connection lifetime.

Use different names for the two queues and different names for the two channels. Start with a lowercase letter or underscore. Use lowercase letters, digits and underscores only. Queue names can have up to 47 characters and channel names up to 63. [Queue setup](#set-up-pgmq) uses the same names as Flask and the Worker.

If only the notification channels change, keep the existing queues. Use the same channel settings for both services and run `docker compose up -d --build api worker` from `infra/local`. No migration or queue setup is needed. Leave `TICKET_READY_CHANNEL` and `TICKET_UPDATED_CHANNEL` unset to use the defaults.

Use positive whole numbers for the batch size and timeouts. Queue visibility is independent of the Worker lease and polling interval. Leave `LISTEN_DATABASE_URL` unset locally to use the connection settings from `DATABASE_URL`. If you override it, use the same `postgresql+psycopg://` format.

## Local services

| Service | Local address |
| --- | --- |
| PostgreSQL | `127.0.0.1:55322` |
| Auth API | `http://127.0.0.1:55321/auth/v1` |
| Storage API | `http://127.0.0.1:55321/storage/v1` |
| Studio | [http://127.0.0.1:55323](http://127.0.0.1:55323) |
| Mailpit | [http://127.0.0.1:55324](http://127.0.0.1:55324) |

## Local Supabase Auth

From `infra/local`, run `docker compose up -d --wait supabase-gateway` to start Auth and its dependencies. Compose supplies the API container with `SUPABASE_URL` and `SUPABASE_ANON_KEY`. Keep the service role key out of the application and browser.

- **Customers** request an email code through `POST /auth/v1/otp`. Read the six-digit code in [Mailpit](http://127.0.0.1:55324) and submit it with the email address and `type: "email"` to `POST /auth/v1/verify`. Codes expire after 10 minutes. Both first and repeat sign-ins use the [same template](supabase/templates/otp.html), served only inside Compose.
- **Business owners** use a manually provisioned account with a password and an enrolled authenticator app. Password sign-in gives `aal1`. A successful TOTP challenge gives `aal2`. Before granting owner access, Flask must verify both sign-in methods and match the Auth user ID to an active `BusinessOwner`.

Use synthetic accounts for testing. Supabase Auth does not create NeatJoy customer or owner records. Never put passwords, codes or tokens in Joy messages.

## Verify the stack

From `infra/local`, check the service status and run a PostgreSQL query.

```sh
docker compose ps
docker compose exec -T supabase-db psql -U postgres -d postgres -c "SELECT current_database(), current_setting('server_version');"
```

Open Studio and select **Storage**. Create a temporary private bucket, upload and download a sample file, then delete the file and bucket. The published port mappings in `docker compose ps` should start with `127.0.0.1`.

## Verify the application database connections

Run these commands from `infra/local`.

```sh
docker compose up -d --build --wait api
curl --fail --include http://127.0.0.1:8000/ready
docker compose run --build --rm alembic current
```

Use `curl.exe` in Windows PowerShell. Flask returns HTTP 200 when PostgreSQL answers its readiness query. Alembic connects and checks the active revision. A fresh database prints no revision until the first application migration is applied.

After [applying the migrations](#apply-application-migrations) and [setting up PGMQ](#set-up-pgmq), run `docker compose run --build --rm worker python -m src.app --once` for one [Worker sweep](../../services/worker/README.md#run-once). This checks the queue and can run multiple eligible Jobs per Ticket. The default Worker command also listens for new messages between sweeps.

Compose passes `DATABASE_URL` to each service and uses `supabase-db:5432` on the Docker network. Flask and the Worker connect as `neatjoy_app` using `LOCAL_SUPABASE_APP_PASSWORD`. Alembic connects as `neatjoy_migrator` using `LOCAL_SUPABASE_MIGRATOR_PASSWORD` and runs explicitly when targeted. When running a Python service or Alembic directly on the host, set `DATABASE_URL` with the `postgresql+psycopg` dialect, the corresponding role and password from the local `.env`, and the host address `127.0.0.1:55322`.

## Apply application migrations

From `infra/local`, run `docker compose run --build --rm alembic upgrade head`. Compose provisions the database roles first. Application tables use the `neatjoy` schema. PostgreSQL sets `customers.updated_at` when a row is updated.

In another environment, provision `neatjoy_app` before applying the migrations, and grant the Alembic login `CREATE` on the target database so it can create the application schema. Keep the `neatjoy` schema outside the Data API's exposed schemas.

## Set up PGMQ

From `infra/local`, run this command once before accepting bookings and decisions.

```sh
docker compose run --build --rm setup-pgmq
```

Compose prepares the database roles first. The [setup command](../../migrations/database/setup_pgmq.py) runs as `postgres`. It enables PGMQ, creates the two durable queues and grants `neatjoy_app` access to send, read, delete and archive messages. These changes succeed or fail together. Normal startup and Alembic migrations skip this step.

Running the command again restores permissions and keeps pending and archived messages. It stops if it finds an incompatible queue.

### Switch to the new queue names

Skip this section for a new database. Setup creates queues under the new names. It leaves the old queues, messages, archives and permissions in place.

1. Pause new requests. Let the current Worker and API finish processing `ticket_execution` and `ticket_events`. Stop both services with `docker compose stop worker api`.
2. Check the old queues in Studio. Both counts must be zero, including messages hidden for retry. If any remain, run the services with the old names until the queues are empty.

   ```sql
   SELECT count(*) AS to_worker FROM pgmq.q_ticket_execution;
   SELECT count(*) AS to_api FROM pgmq.q_ticket_events;
   ```

3. Remove old `PGMQ_EXECUTION_QUEUE` and `PGMQ_EVENTS_QUEUE` overrides from your shell and `.env` to use `pgmq_to_worker` and `pgmq_to_api`. Keep intentional custom names consistent across all three services.
4. From `infra/local`, run `docker compose run --build --rm setup-pgmq`. Check the two names it prints, then run `docker compose up -d --build api worker`.

## Trial booking rules

The [quote Workflow](workflows/prepare_quote.json) uses three editable JSON files. These are local examples. Service scope, coverage, times and prices still need owner approval before customer use.

| File | What to edit |
| --- | --- |
| [service_rules.json](booking-rules/service_rules.json) | Service checklist, exclusions, frequencies, postcodes, automatic quote limit and links to the assessment profile and pricing plan. |
| [assessment_rules.json](booking-rules/assessment_rules.json) | Questions, answer options, conditional follow-ups and owner review triggers. |
| [pricing_rules.json](booking-rules/pricing_rules.json) | Base minutes per bathroom, adjustments by answer, hourly rate, setup time, booking adjustments, rounding and minimum price. Monetary values use AUD cents. |

The trial offers one comprehensive, one-off bathroom clean in postcodes `2154` and `2155`. Ask about concerns once per booking. Record `concerns: []` only when the customer confirms there are none. Assess size, buildup and shower presence separately for each bathroom. A glass screen question applies only when a shower is present.

Heavy buildup, unusually large rooms, fragile surfaces, hazards, requests outside the checklist or more than three bathrooms require owner review before quoting. A postcode outside the trial area is unsupported.

### Example calculation

A standard bathroom with light buildup and a glass-screen shower takes 60 cleaning minutes. A compact bathroom with moderate buildup and no shower takes 65. At AUD 80 per hour, the combined cleaning cost is AUD 166.67. A single AUD 10 reduction for multiple bathrooms and rounding to the nearest dollar give **AUD 157**. Ten setup minutes bring the scheduled workload to **135 minutes**. Setup time adds no charge. The minimum per booking is AUD 89.

### Publication and verification

After [applying the migrations](#apply-application-migrations), review the trial files and run this one-off command from `infra/local` to publish them to local Supabase.

```powershell
docker compose run --build --rm setup-config
```

The [setup command](../../services/worker/src/setup_config.py) discovers `*.json` files in the three directories below. It checks the complete configuration before writing and publishes everything in one transaction. A failure rolls back all changes. On success it prints the active revisions by key. Normal startup never runs this command.

- [booking-rules/](booking-rules/) contains the three [booking rules](../../docs/spec.md#publishing-booking-rules). Each filename without `.json` is its ContextItem key. Each file contains only the rule content.
- [workflows/](workflows/) contains one Workflow per file with `key`, `name` and `definition`. See [prepare_quote.json](workflows/prepare_quote.json). The Worker checks the graph, registered handlers, inputs and recovery policies.
- [ticket-types/](ticket-types/) contains one TicketType per file with `key`, `name` and `job_plan.jobs`. Each Job has a `name` and `workflow_key`. The publisher preserves Job order and resolves each key to the published Workflow ID. See [booking.json](ticket-types/booking.json).

Workflow and TicketType keys are independent of their filenames and must be unique within each directory. Include every referenced Workflow in the same publication. The booking TicketType key must match Flask’s `BOOKING_TICKET_TYPE_KEY` (default `booking`). Keep the quote handlers together in one of its Jobs. The internal `reconciliation` key remains reserved.

Rerunning unchanged files keeps their IDs. A changed Workflow creates a new revision for every included TicketType that uses it. Existing Tickets keep their original plans and rule references. Omitting a file does not retire a published record.

Use `docker compose run --rm setup-config --help` for options. With the Worker environment and `DATABASE_URL` configured, the equivalent host command from `services/worker` is `python -m src.setup_config`. Use `--directory` to supply another directory with the same three subdirectories.

The [trial tests](../../services/worker/src/tests/test_trial_booking_rules.py) read these files directly. With the [Worker test environment](../../services/worker/README.md#run-the-full-worker-test-suite) and PostgreSQL server tools on PATH, run from the repository root.

```powershell
$env:PYTHONPATH = (Resolve-Path packages).Path + ';' + (Resolve-Path services/worker/src).Path
$env:NEATJOY_RUN_CONCURRENCY_TESTS = "1"
python -m pytest -q services/worker/src/tests/test_trial_booking_rules.py services/worker/src/tests/test_setup_config.py
```

The older [booking-rules.sql](booking-rules.sql) supplies two inactive drafts for legacy Workflow tests. Skip it when setting up the current trial.

## Stop the project

Run `docker compose stop` from `infra/local` to stop the services and keep their local data. `docker compose down` removes the containers and keeps the named volumes. Use synthetic data for development and tests.
