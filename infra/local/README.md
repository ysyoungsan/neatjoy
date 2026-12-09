# Local development

This Docker Compose project runs Supabase alongside the Flask API and Worker. Supabase provides PostgreSQL 17, Storage, Studio, Auth, and Mailpit. Flask is NeatJoy’s business API. [Alembic](../../migrations/database/) owns NeatJoy’s application schema. The Supabase database image and its initialisation scripts create the platform-managed objects.

## Start Supabase

Start Docker with Linux containers and Docker Compose v2, and make sure Python 3 is available. From the repository root, run the following commands.

```sh
cd infra/local
python init-supabase-env.py
docker compose up -d --wait supabase-studio supabase-mail
```

The Python script creates the ignored `infra/local/.env` file with local database and Supabase credentials. It preserves credentials if you run it again. Compose starts the dependencies and pulls the pinned images on the first run.

| Service | Local address |
| --- | --- |
| PostgreSQL | `127.0.0.1:55322` |
| Storage API | `http://127.0.0.1:55321/storage/v1` |
| Studio | [http://127.0.0.1:55323](http://127.0.0.1:55323) |
| Mailpit | [http://127.0.0.1:55324](http://127.0.0.1:55324) |

## Verify the stack

From `infra/local`, check the service status and run a PostgreSQL query.

```sh
docker compose ps
docker compose exec -T supabase-db psql -U postgres -d postgres -c "SELECT current_database(), current_setting('server_version');"
```

Open Studio and select **Storage**. Create a temporary private bucket, upload and download a sample file, then delete the file and bucket. The published port mappings in `docker compose ps` should start with `127.0.0.1`.

## Stop the project

Run `docker compose stop` from `infra/local` to stop the services and keep their local data. `docker compose down` removes the containers and keeps the named volumes. Use synthetic data for development and tests.
