---
name: flask-api
description: Implement or refactor Confoli Flask factories, blueprints, Pydantic API boundaries, error handling, and HTTP tests.
---

# Confoli Flask API

Inspect the actual backend manifests and tests. Read [the reviewed Flask reference](references/btg-flask-reference.md) when adapting the supplied archive. Confoli uses Pydantic for Python contracts; the reference's Marshmallow/flask-smorest decorators are examples to translate, not a second required validation stack.

- Build the app through a factory with explicit settings/test overrides and injectable dependencies. Initialise unbound extensions after configuration; keep per-app dependencies separate so test instances do not share stores or executors. Fail deployment startup on missing required secrets instead of using demonstration defaults.
- Organise HTTP features with blueprints and suitable view functions or MethodViews. Keep routing, identity extraction and error mapping at the boundary; application operations should remain callable by the worker without a request context. A blueprint does not require another deployed service.
- Use Pydantic input/output models with deliberate policies for coercion, unknown fields, nulls and bounds. Enforce request byte/file limits as well as field limits. Validate untrusted upstream/model data before persistence or serialization; dumping a model is not the validation step.
- Keep create, PATCH and public-output models distinct where their rules differ. Preserve omitted versus explicitly null fields; for Pydantic 2, use `model_dump(exclude_unset=True)` for patch changes and apply only allowed fields. Never accept ownership from client metadata.
- Do not pass Pydantic models directly to Marshmallow-specific decorators and assume compatibility. Use explicit route validation/serialization or a verified Pydantic integration, with API documentation aligned to the actual Zod/Python wire contract.
- Verify authentication and ownership at protected entry points. Raw user/tenant headers, a job ID, an email address or an `/internal` path do not establish authority. Authenticate worker callbacks if used.
- Map domain, validation and transport failures to the documented safe JSON contract. Select safe error paths/codes; do not expose Pydantic input/context, database URLs, upstream bodies or raw exception strings.
- Give outbound clients finite timeouts, bounded response sizes and an operation-wide retry budget. Handle bad status, malformed JSON and invalid response models separately. A timeout does not prove the upstream write or inference did not happen.
- Return accepted job identity only after a durable original/job handoff. Use the separate worker for long processing; do not pass request proxies or ORM sessions into queued tasks. Keep application-context setup at process entry points where needed.
- Use the selected SQLAlchemy 2 ORM and psycopg 3 driver through shared Python repositories/application operations; see [the data-access skill](../sqlalchemy-data-access/SKILL.md). Give each request/application transaction or worker operation its own session, close/roll back reliably and keep Pydantic DTOs separate from ORM records. Alembic owns application migrations; Flask-SQLAlchemy/Flask-Migrate are not required merely because the archive uses them.
- Scope database sessions/transactions, roll back failed writes and enforce conflicts/idempotency with constraints and conditional updates. Do not hold transactions open across model calls or migrations.
- Use a production WSGI entry point for deployment. Keep development-server commands local, and distinguish cheap liveness checks from bounded dependency readiness checks.

Use declared pytest tooling and Flask test clients when implemented, with injected stores/HTTP/model clients. Check malformed input, omitted/null PATCH fields, safe errors, ownership, timeouts and accepted-job recovery as relevant. Report syntax checks, mocked tests and live integration separately.
