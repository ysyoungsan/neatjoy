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

After [applying the migrations](#apply-application-migrations), run `docker compose run --build --rm worker python -m src.app --once` for one [Worker polling sweep](../../services/worker/README.md#run-once). This can initialise Tickets and finish pending closures even without business handlers. With handlers registered, a single sweep can run multiple eligible Jobs per Ticket. The default Worker command polls continuously.

Compose passes `DATABASE_URL` to each service and uses `supabase-db:5432` on the Docker network. Flask and the Worker connect as `neatjoy_app` using `LOCAL_SUPABASE_APP_PASSWORD`. Alembic connects as `neatjoy_migrator` using `LOCAL_SUPABASE_MIGRATOR_PASSWORD` and runs explicitly when targeted. When running a Python service or Alembic directly on the host, set `DATABASE_URL` with the `postgresql+psycopg` dialect, the corresponding role and password from the local `.env`, and the host address `127.0.0.1:55322`.

## Apply application migrations

From `infra/local`, run `docker compose run --build --rm alembic upgrade head`. Compose provisions the database roles first. Application tables use the `neatjoy` schema. PostgreSQL sets `customers.updated_at` when a row is updated.

In another environment, provision `neatjoy_app` before applying the migrations, and grant the Alembic login `CREATE` on the target database so it can create the application schema. Keep the `neatjoy` schema outside the Data API's exposed schemas.

## Load booking rule drafts

After applying the migrations, run this optional PowerShell command from `infra/local` to add the two [booking ContextItems](booking-rules.sql).

```powershell
Get-Content -Raw .\booking-rules.sql | docker compose exec -T supabase-db psql -X -U postgres -d postgres -v ON_ERROR_STOP=1
```

The script inserts `service_rules` v1 and `pricing_rules` v1 as inactive drafts. Reruns preserve existing IDs, activation settings and later versions. Conflicting v1 content rolls back both inserts.

These two drafts support the legacy Workflow. The updated [prepare_quote definition](prepare-quote.json) needs [three published rule revisions](../../docs/spec.md#booking-drafts-and-confirmation) and a TicketType referencing the updated Workflow. Neither the seed nor Worker startup publishes them. The [trial prices](../../docs/spec.md#31-initial-services) and service area still need confirmation.

## Stop the project

Run `docker compose stop` from `infra/local` to stop the services and keep their local data. `docker compose down` removes the containers and keeps the named volumes. Use synthetic data for development and tests.
