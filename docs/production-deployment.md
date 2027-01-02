# NeatJoy production deployment

Start with sections 1 and 2 for the first deployment. Repeat sections 3 and 5 for each release. Update this checklist when a service, permission or setting changes.

Flask saves booking requests. The Worker listens for new work and also checks PostgreSQL every 30 seconds by default. The current booking Workflow covers Quotes and approvals. Accepting a Quote does not book an appointment or take payment.

Complete the database setup in section 4 before starting Flask and the Worker. Flask consumes Ticket events. Live website updates are still planned.

## 1. Set up Supabase Cloud once

Use a separate project for production. Keep the [local Docker setup](../infra/local/README.md), Mailpit, test accounts and trial prices out of production.

- [ ] Create the production Supabase project. Record the project reference and confirm who can restore a [database backup](https://supabase.com/docs/guides/platform/backups).
- [ ] Create `neatjoy_migrator` and `neatjoy_app` with separate passwords before the first migration. Give the migrator permission to create the `neatjoy` schema and Alembic version table. The migrations grant the app access.
- [ ] Keep the `neatjoy` schema outside the public Data API. Use encrypted database connections.
- [ ] Configure [production email delivery](https://supabase.com/docs/guides/auth/auth-smtp). Include `{{ .Token }}` in both the sign-up and returning customer [email templates](https://supabase.com/docs/guides/auth/auth-email-passwordless) so customers receive a one-time code.
- [ ] Verify the owner's email in Supabase Auth. Set up a password and an authenticator app for the second sign-in step.
- [ ] Before enabling uploads, create [private Storage buckets](https://supabase.com/docs/guides/storage/buckets/fundamentals), test file access and plan file backups separately.

## 2. Configure Railway

Deploy [Flask](../services/api/Dockerfile) and the [Worker](../services/worker/Dockerfile) as separate services. Build both images from the repository root so they include the shared Python package. The [Next.js website](../services/web/) should send business requests to Flask. Keep the Worker private.

Set each service's variables in Railway. Keep credentials out of Git, browser code and logs. Never copy `infra/local/.env` into production.

| Where | What to set |
| --- | --- |
| Flask, Worker and configuration task | Set `DATABASE_URL` for `neatjoy_app`. Use the `postgresql+psycopg://` prefix for all database URLs. |
| Migration task only | Set `DATABASE_URL` for `neatjoy_migrator` using a direct connection. |
| Flask sign-in | Set `SUPABASE_URL` and `SUPABASE_ANON_KEY` for the production project. Check `SUPABASE_JWT_ISSUER` against the project's token issuer. The default is the project URL plus `/auth/v1`. |
| Guest sessions | Use HTTPS and set `GUEST_SESSION_COOKIE_SECURE=true` in Flask. |
| Joy in Flask | Set `OPENAI_API_KEY` and `JOY_MODEL` together. Leave both blank to disable Joy. |
| Flask and configuration task | Use the same `BOOKING_TICKET_TYPE_KEY`. The default is `booking`. |
| Worker | Start with one replica. Review [polling, lease and recovery settings](../services/worker/src/config.py) before changing the defaults. |

**Before launch**, replace Flask's development server with a [production server](https://flask.palletsprojects.com/en/stable/deploying/) that runs `src.app:app` from `services/api`. Have it listen on `0.0.0.0` using Railway's `PORT`. Set the [health check](https://docs.railway.com/deployments/healthchecks) to `/ready`.

## 3. Release the application

1. Test in a separate environment. Confirm the production project and backup. Record the previous release. For the first release with queues, complete the database setup in section 4 before running migrations.
2. Run [Alembic](../migrations/database/alembic.ini) once from the repository root using the [migration environment](../migrations/database/requirements.txt) and `neatjoy_migrator`. Stop if the upgrade fails or the revision from `current` differs from `heads`.

   ```sh
   python -m alembic -c migrations/database/alembic.ini heads
   python -m alembic -c migrations/database/alembic.ini upgrade head
   python -m alembic -c migrations/database/alembic.ini current
   ```

3. On first setup, an administrator must add the owner's Auth user ID to [`neatjoy.business_owners`](../packages/backend_core/db/models/business_owner.py) and set `is_active` to true. The default is false.
4. On the first release or when configuration changes, run the [publisher](../services/worker/src/setup_config.py) from `services/worker` in the Worker image. Supply the approved files in `booking-rules/`, `workflows/` and `ticket-types/`. Replace the example path with their parent directory inside the container. The default path points to local trial files.

   ```sh
   python -m src.setup_config --directory /path/to/approved-config
   ```

5. Record the published versions. Check the service area, prices, Workflow and TicketType.
6. Run `python -m src.app --check-config` in the Worker image. Start the Worker with `python -m src.app` and deploy Flask. Keep migrations and publication separate from service startup.

## 4. PGMQ and LISTEN/NOTIFY setup

PGMQ stores messages in PostgreSQL. `NOTIFY` wakes a service that has subscribed with `LISTEN`. The service reads its queue and checks the saved records before acting.

| Consumer | Durable PGMQ queue | Notification channel | Example |
| --- | --- | --- | --- |
| Worker | `pgmq_to_worker` | `notify_to_worker` | Flask records a Quote decision or the Worker creates a reconciliation Ticket. |
| Flask API | `pgmq_to_api` | `notify_to_api` | The Worker requests an Approval. |

### Database setup

- [ ] Confirm that the project supports [Supabase Queues](https://supabase.com/docs/guides/queues/quickstart). Keep queue access through the Data API turned off.
- [ ] Give the [queue setup command](../migrations/database/setup_pgmq.py) its own direct `DATABASE_URL` for the database administrator who owns or can install PGMQ. Keep these credentials out of Flask, the Worker and Alembic. Set `PGMQ_EXECUTION_QUEUE` and `PGMQ_EVENTS_QUEUE` to match both services. Reserve these two names for NeatJoy.
- [ ] When changing queue names, pause submissions and let the existing services finish processing both queues. Stop the old services and check that both queues are empty, including messages waiting for retry. Switch all instances together. Review old grants and archives separately after the change.
- [ ] From the repository root with the [migration dependencies](../migrations/database/requirements.txt) installed, run `PYTHONPATH=packages python -m migrations.database.setup_pgmq`. This enables PGMQ, creates both durable queues and sets permissions in one transaction. A rerun keeps messages and resets grants on the two queues and their archives. Changing names leaves the old queues and their grants in place.
- [ ] Check the version and owner with `SELECT extversion, extowner::regrole FROM pg_extension WHERE extname = 'pgmq';`. Local tests use PGMQ 1.5.1 with `postgres` as owner. Repeat the [isolated setup tests](../services/worker/README.md#test-pgmq-setup) when changing the PostgreSQL image or PGMQ version.
- [ ] Check that `neatjoy_app` can send, read, delete and archive messages on both queues. It should have no access to unrelated queues or archived message content. Verify that `anon`, `authenticated`, `service_role` and `neatjoy_migrator` have no queue access.

### Flask and Worker

- [ ] Check the [shared messaging settings](../infra/local/README.md#shared-messaging-settings) in Railway. Use the same queue and channel names in Flask and the Worker. Match the grants to the two queues you created. When only channel names change, redeploy both services together and keep the existing queues.
- [ ] Give each listener a dedicated [direct or session-mode connection](https://supabase.com/docs/guides/database/connecting-to-postgres). If `DATABASE_URL` uses transaction pooling, set `LISTEN_DATABASE_URL` in both services to a direct or session-mode URL for the same database. Include these connections when planning replica counts.
- [ ] Check that each new Ticket publishes one `ticket_created` message. Each first owner or customer decision publishes one `approval_decided` message with the Ticket and Approval IDs. Retrying a request must not publish a second message. Check that the notification payload is empty.
- [ ] Check the [Worker events](../services/worker/README.md#events-for-flask) in `pgmq_to_api`. Expect one event for each Ticket status change and one for each new request. Verify that a rollback leaves no event or notification.
- [ ] Start the [Flask consumer](../services/api/README.md#ticket-events) after the server creates its process. Keep `app.extensions["ticket_events"].running()` open for the life of that process and close it on shutdown. Importing `src.app:app` alone does not start it.
- [ ] Check that Flask reads the queue after subscribing, reconnecting and receiving a notification. Check periodic retries and confirm that only the intended customer or active owners receive an internal update.
- [ ] Confirm that the Worker reads the execution queue on startup and after reconnecting. Create a booking and approve its Quote while the Worker is idle. Check that each change wakes it before the next sweep. Check that periodic sweeps still find missed updates, delayed retries and expired leases.

### Flask live updates

- [ ] Review the [Flask stream settings](../infra/local/README.md#shared-messaging-settings). Keep the heartbeat interval shorter than the proxy's idle timeout and the stream lifetime.
- [ ] Test [both event streams](../services/api/README.md#server-sent-events) with customer and owner tokens. Confirm that a guest or the wrong role cannot connect. Verify that streams close by token expiry.
- [ ] Check that the proxy forwards the first event and heartbeats immediately. Allow enough server threads for open streams and ordinary requests.
- [ ] When Next.js connects, verify access on every connection. Check that each tab receives `sync` on reconnect and refreshes current data.
- [ ] Submit an Approval decision from one tab. Check that the other tabs for that customer or the active owners refresh. A retry should send no extra update.
- [ ] Share updates between API processes before serving live connections from multiple processes. Only the process that consumes the queue message receives the internal signal. Test delivery when a different Flask instance holds the browser connection.

## 5. Verify the release and recover from failures

- [ ] Check that `GET /health` and `GET /ready` return HTTP 200. The first checks Flask. The second also checks database access. Confirm the Worker is polling and review its logs for errors.
- [ ] In the test environment, verify customer email sign-in, owner password and second factor, and a booking through Quote approval. Check that another customer cannot view the Quote.
- [ ] When queues are enabled, test both directions in the test environment. A rolled-back change must send nothing. Interrupt a Worker before it acknowledges a message. Check that another Worker can safely receive it again without creating duplicate Quotes or Approvals.
- [ ] If the release fails, pause affected services and preserve pending messages. Restore the previous application release only if it works with the current schema and published rules. Review database recovery separately before reversing a migration or restoring a backup.
