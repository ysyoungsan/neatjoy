---
name: python-ai-service
description: Implement or review Confoli Flask APIs, durable Python jobs, local Ollama adapters, validation, and reference persistence.
---

# Python Consolidation Service

Read [confoli-requirements.md](../../../docs/confoli-requirements.md) and the actual backend manifests and tests. Use Flask and Python for the API and worker, with Pydantic for Python contracts. Prefer explicit application workflows; CrewAI and n8n are not prerequisites. For HTTP assembly and transport behavior, read [the Flask API skill](../flask-api/SKILL.md); for the supplied archive's job/persistence examples, read [the processing review](references/btg-processing-reference.md).

Use SQLAlchemy 2, psycopg 3 and Alembic for Python persistence. Flask and the worker share repositories and application operations, with separate sessions per concurrent operation and Alembic as the migration authority for application-owned tables. Read [the data-access skill](../sqlalchemy-data-access/SKILL.md) when changing persistence. Pydantic remains Python validation; ORM objects are not public API contracts. Next.js collection access goes through Flask.

Keep HTTP handlers thin, with separate application operations, parsers, retrieval, model adapters, validation, and persistence. Use a Flask application factory with injectable settings and dependencies; imports and app assembly should not run inference, migrations, or network requests.

## Contracts and ownership

- Validate requests and decoded model responses at runtime. Use Pydantic for typed Python boundaries and a shared API schema aligned with the web client's Zod contracts. Validate before serialization/persistence; reference Marshmallow schemas are examples to translate, not a selected dependency.
- Distinguish original source content, user notes, and generated proposals. A model may propose a topic or change; application code owns authorised persistence.
- Derive account identity from verified authentication. Apply ownership checks to source lookups, jobs, search, citations, revisions, and export, including privileged worker operations.
- Keep create, partial-update, and output fields intentional. Omitted fields must not silently acquire defaults that overwrite stored values.
- Validate proposed source IDs against the current account, source versions, and retrieved passages. Existing IDs alone do not establish claim support.
- Return structured domain errors without raw prompts, source bodies, credentials, or internal exception details.

## Jobs and reference updates

Use a durable queue and separate worker for accepted document processing. An in-process executor or background task attached to a Flask request is not restartable execution.

- Save an original durably before acknowledging it. Record processing coverage and stage-specific failures.
- Keep application operations reusable outside Flask request context. A worker should receive explicit settings, ownership, and job identity.
- Make extraction, indexing, model work, and reference commits safe to retry. Use stable job identities and database constraints, not only pre-insert checks. Atomically claim work, recover expired leases, bound attempts, and reject status/commit writes from stale attempts. Record ambiguous model outcomes rather than assuming a timeout means no work occurred.
- Apply reference revisions with a transaction and version check or equivalent concurrency control. Preserve earlier successful content and show unincorporated sources on failure.
- Keep personal writing separate. Honour explicit corrections and restores so an automatic retry cannot undo a user's choice.
- Propagate deletions and replaced versions to retrieval and derived claims. Keep application table/index/policy changes in the reviewed Alembic history and exclude Supabase-managed schemas.

## Local inference and cost

Use explicit local Ollama endpoints and installed model identities. Keep model calls behind replaceable adapters, with finite timeouts, bounded context, and a combined retry budget. No implicit hosted fallback or cloud-only helper model is part of the current phase.

Use ordinary parsers for selectable PDF and webpage text. Cache reusable extraction and embeddings, and update affected reference sections. Persist processing usage and distinguish validation failures from legitimate no-change outcomes.

Read [source and processing conventions](references/source-conventions.md) when implementing source locations, persistence, concurrent updates, or retry and deletion behaviour.

## Verification

Use declared Python tooling and pytest once present. Unit tests use replaceable dependencies; real local inference checks are separate.

Exercise the changed boundaries: input rejection, account isolation, citation eligibility, unsupported claims, failed jobs, duplicate retries, concurrent revisions, preserved notes, and finite repair budgets. Report mocked, live, and not-run checks separately. Measure actual processing and retry cost before promoting a model choice.
