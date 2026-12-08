# Reviewed Python/Flask reference

## Scope and provenance

Reviewed on 2026-10-18 from `C:/YS_/Projects_Docs/refs_starter/buildtogreat-v2-python-flask.zip`. Paths below are archive entries relative to its root, not Confoli implementation. The review covers representative Flask factories, schemas, service operations, HTTP clients, job persistence and deployment entry points. Python source was syntax-parsed without imports; the applications, migrations, containers and provider calls were not run. Secret manifests, environment files, compiled bytecode and built frontend bundles were excluded from code inspection.

## Reference versions and Confoli selection

Requirements files pin Flask `3.0.3`, flask-smorest `0.44.0`, Marshmallow `3.21.3` and Requests `2.32.3`. Identity uses Flask-SQLAlchemy `3.1.1`, Flask-Migrate `4.1.0`, Alembic `1.13.2` and PyJWT `2.9.0`; essay-core pins SQLAlchemy `2.0.36`. Reviewed Dockerfiles use Python `3.11-slim`. These are source declarations, not installed Confoli packages or current version recommendations.

**Confoli has selected Pydantic** for typed request/response and decoded model contracts. Translate the archive's Marshmallow field, nesting and bound concepts into Pydantic; do not adopt Marshmallow or flask-smorest merely to match the example. Their `arguments`/`response` decorators do not become Pydantic integrations by replacing a class name. Choose explicit route validation/serialization or a tested adapter, with one authoritative Python contract per boundary.

Confoli now selects SQLAlchemy 2, psycopg 3 and Alembic for persistence, with shared Python repositories for Flask and the worker. The archive's Flask-SQLAlchemy/Flask-Migrate wrappers and pinned versions remain reference details, not required Confoli dependencies. Use the [SQLAlchemy data-access skill](../../sqlalchemy-data-access/SKILL.md) when adapting its database operations.

## Useful source patterns

| Archive entry | Pattern and adaptation |
| --- | --- |
| `services/identity-service/src/app.py`, `services/identity-service/src/extensions.py` | Factory assembly, configuration before extension `init_app`, and feature blueprint registration. Add explicit settings/dependency injection for isolated test apps. |
| `services/identity-service/src/resources/users.py`, `services/identity-service/src/services/user_ops.py` | HTTP resource methods delegate to operation functions. Keep reusable domain operations independent of Flask `abort`/request context when adapting them for workers. |
| `services/identity-service/src/schemas.py` | Separate create/update/output intent and read-only output metadata. Translate the useful shape into Pydantic, correcting PATCH defaults below. |
| `services/gateway-service/src/services/proxy.py`, `apps/essay/services/essay-core/src/services/ai_client.py` | Explicit target URLs, a forwarded-header allowlist and finite HTTP timeouts. Add safe errors, response bounds and runtime response validation. |
| `apps/essay/services/essay-core/src/resources/reviews.py` | A 202 response with job identity and a separate status/result endpoint. Reuse the API shape with Confoli's durable processing design. |
| `apps/essay/services/essay-core/src/services/review_job_store.py` | Parameterized SQL, transaction context and persisted job/result/usage data. See the processing note for concurrency and deletion corrections. |

## Findings before reuse

| Source evidence | Confoli adaptation |
| --- | --- |
| Login takes only email (`services/identity-service/src/resources/auth.py`, lines 15-20); `login_by_email` finds that user and immediately issues a token (`services/identity-service/src/services/auth_ops.py`, lines 24-45). | This is a development authentication stub. A supplied email cannot establish identity. Use the chosen identity mechanism and verify credentials or a trusted provider assertion before issuing/accepting sessions. |
| Essay gateway relays caller `X-User-Id`/tenant headers (`services/gateway-service/src/resources/essay.py`, lines 10-15); core builds actors from them (`apps/essay/services/essay-core/src/resources/reviews.py`, lines 99-123). Workspace jobs can also acquire owner metadata from the body, and a missing stored owner is accepted by the access check (lines 225-232, 303-311). | Derive the actor from verified identity, reject missing ownership, and scope record access before returning data. Header relay is not identity verification. |
| `MembershipUpdateSchema` inherits `load_default="active"` and `load_default=False` (`services/identity-service/src/schemas.py`, lines 56-78), and PATCH passes loaded fields to update logic. | Omitted status/owner fields can be overwritten. Use a Pydantic patch model and exclude unset fields; distinguish explicit null, omitted and actual defaults. Test an update to just one field. |
| `Blueprint.response` and the reference's schema declarations serialize output; required fields in a dump do not establish that upstream/model output was validated. | Explicitly validate decoded output with Pydantic before use. Serialization and valid shape do not establish source support or account authorization. |
| The HTTP proxy/client returns internal URLs, raw exception detail or upstream response text; `_run_review_job` stores `str(exc)` as public job error text. | Map failures to safe error codes/messages. Keep private source bodies, credentials and internal endpoint details out of client errors and logs. |

The identity configuration contains development database/JWT defaults; migration setup prints database URLs (`migrations/tenant/env.py`, lines 19-20). Validate required deployment settings and remove credential-bearing logging when adapting. No secret values are needed in documentation or tests.

## Configuration, deployment and verification

Factories currently have no explicit settings/dependency arguments, while several resource dependencies are module globals. Build isolated app instances with injected dependencies rather than changing global environment variables per request. Reviewed Dockerfiles run `python -m src.app`, whose entry point uses `app.run`; select a production WSGI server for deployed Confoli services.

Use logical modules from this reference, keeping Confoli's API/worker/local Ollama and external Supabase Cloud arrangement. The archive's gateway/identity/tenant platform, per-tenant databases, provisioning and Kubernetes deployment are not required to reproduce the useful Flask patterns. Keep migration ownership explicit and compare connection/process overhead with the MVP's cost constraints.

No pytest suite or Python test configuration is included in the archive. Syntax parsing does not establish build/runtime compatibility, authentication safety or durable processing. Verify the implemented boundary with Flask client/pytest tests and separate integration checks.

Primary guidance: [Flask factories](https://flask.palletsprojects.com/en/stable/patterns/appfactories/), [Flask testing](https://flask.palletsprojects.com/en/stable/testing/), [production deployment](https://flask.palletsprojects.com/en/stable/deploying/), [flask-smorest response serialization](https://flask-smorest.readthedocs.io/en/latest/response.html), [Marshmallow dump/load behavior](https://marshmallow.readthedocs.io/en/stable/marshmallow.schema.html), [Pydantic validation](https://docs.pydantic.dev/latest/concepts/models/), [Pydantic serialization and exclude-unset](https://docs.pydantic.dev/latest/concepts/serialization/). Match APIs to the actual installed versions.
