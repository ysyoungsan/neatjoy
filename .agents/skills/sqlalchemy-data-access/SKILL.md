---
name: sqlalchemy-data-access
description: Implement or review Confoli SQLAlchemy 2 and psycopg 3 data access, transactions, Alembic migrations, and account-scoped PostgreSQL retrieval.
---

# Confoli Python Data Access

SQLAlchemy 2 is the selected ORM, psycopg 3 the PostgreSQL driver, and Alembic the application migration tool. Pydantic remains Python validation, aligned with Zod; keep database models separate from wire models. Inspect actual manifests, models, repositories, session configuration and migrations before claiming these are installed or implemented. Read [the persistence boundaries](references/confoli-persistence.md) when changing ownership, concurrency, migrations or connection configuration.

- Keep collection persistence in shared Python application/repository modules used by Flask and the separate worker. Next.js and future mobile clients use Flask APIs; do not introduce a TypeScript data service or duplicate consolidation rules.
- Use version-compatible SQLAlchemy 2 typed mappings and `select`/session APIs. Configure the explicit `postgresql+psycopg` dialect so a bare PostgreSQL URL does not accidentally select a different driver. Flask-SQLAlchemy and Flask-Migrate are optional wrappers, not selected dependencies.
- Reuse process-owned engines/session factories with bounded pools. Give each concurrent request/application transaction or worker operation its own session; never pass a live session in a job payload or share it across threads/tasks. Account for API processes, worker concurrency and overflow against Supabase limits.
- Make transaction ownership explicit in application operations. Commit/roll back and close reliably; do not hold a transaction across inference, parsing, external HTTP or user waiting. A committed status row alone does not create durable execution.
- Enforce account scope using verified identity on lookups, joins, search, histories and exports. ORM mappings and Pydantic validation do not authorise access. Test the actual database role/RLS behavior, including privileged worker access.
- Use constraints and atomic conditional writes for idempotent saves/jobs, source versions, revision compare-and-swap, lease ownership and tombstones. Reject stale worker commits and preserve personal notes and restore intent.
- Keep PostgreSQL FTS/pgvector, source locations, account/deletion filters and embedding identity aligned. Parameterize SQL values and handle identifiers safely; do not concatenate user text. Bound result sets and avoid N+1 reads or full-library scans.
- Use one reviewed Alembic history for Confoli-owned application objects. Limit discovery to those objects, preserve custom indexes/extensions/policies, and exclude Supabase-managed schemas. Autogenerate produces candidates requiring review; it is not proof that renames or custom PostgreSQL objects are handled correctly. No `create_all` or automatic migration at import/startup.
- Keep database records separate from public Pydantic DTOs; explicitly map IDs, dates, numeric/vector fields and allowed output. Avoid serializing ORM internals, credentials or lazy-loaded unrelated records.
- Keep Supabase Cloud external to Compose. Select TLS, connection/pooler mode and prepared-statement behavior for the actual deployment/driver. Reuse the existing project; adding this stack does not require another database, broker or paid service.

Verify changed behavior proportionally with pytest and disposable PostgreSQL fixtures when implemented: migrations, rollback/recovery, account isolation, duplicate/concurrent claims, deleted inputs, revision conflicts and FTS/vector filtering. SQLite or mocked repositories do not establish PostgreSQL/RLS guarantees. This skill alone does not authorise applying migrations to a live database.
