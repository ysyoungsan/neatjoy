# Flask reference: processing and persistence

Static review on 2026-10-18 of `C:/YS_/Projects_Docs/refs_starter/buildtogreat-v2-python-flask.zip`. Paths below are archive entries relative to its root. Read these as implementation examples to adapt; Confoli's selected Python contract library is Pydantic.

## Accepted work and restart recovery

`apps/essay/services/essay-core/src/resources/reviews.py` persists a job, then submits it to a process-local `ThreadPoolExecutor` (lines 303-320). The executor is lazily created in the Flask process (lines 66-70); `_run_review_job` enters an app context to use services (lines 205-214). That makes database access work in that process, but does not create durable execution. A restart after saving or during processing can strand work; the reviewed code contains no durable queue claim/recovery mechanism.

Confoli must durably save the original and recoverable processing intent before acknowledging acceptance. Use a transactional job/outbox or another chosen durable queue, with a separate worker, atomic claiming, finite leases/recovery and bounded attempts. Pass stable identities and reload authorized source versions; do not enqueue request objects or live ORM sessions. This requirement does not choose Celery, Redis, n8n or another new service.

## Status, ownership and concurrent writes

`DatabaseBackedReviewJobStore` in `apps/essay/services/essay-core/src/services/review_job_store.py` provides parameterized writes inside `engine.begin` and stores status, result, usage and timestamps. Reuse persisted processing metadata, with corrections:

- `get_job` scans tenant databases for an ID (lines 111-125). Confoli should use an account-scoped query in its selected Supabase schema; a job ID is not an access credential.
- Status and completion read a record then upsert the whole snapshot, with no lease/version condition. Reject stale attempts and invalid transitions at the database write. A late callback must not replace a completed result or a newer retry.
- The internal status endpoint has no code-level caller check (`apps/essay/services/essay-core/src/resources/reviews.py`, lines 364-372). If callbacks are used, authenticate the service caller and validate ownership/job attempt as well as Pydantic shape; an internal URL prefix is not authority.
- Every upsert supplies `is_deleted=False`/`deleted_at=None` and updates those columns on conflict (store lines 212-241). Do not copy this into Confoli deletion handling: a stale completion must not revive a deleted item/job or restore its evidence.

Use the selected SQLAlchemy 2/psycopg 3 persistence layer with explicit transaction/session ownership, database uniqueness for duplicate submissions, and revision/attempt checks for generated commits. Flask and the worker share repository code, not live sessions; Alembic owns application schema/index/policy changes. Avoid holding a database transaction while inference runs. Reuse completed extraction/embedding stages; record failed and ambiguous model attempts as work performed. Idempotent durable writes do not guarantee exactly-once inference after a lost response.

## Boundaries that affect cost

`apps/essay/services/essay-core/src/preview_limits.py` bounds text sizes and uses an in-memory limiter. Its counters are per process and reset on restart; identity comes directly from `X-Forwarded-For` (lines 42-45). Keep limits enforceable across the actual deployment and trust forwarded identity only through configured proxies. Do not add a new cache service solely to reproduce this example; choose the smallest reliable shared budget mechanism needed by the pilot.

The HTTP client sets a timeout, but directly returns decoded JSON or forwards upstream error text. Validate response models with Pydantic, bound bytes/context/retries across the whole operation, and return sanitized failures. Timeout/retry accounting must include work whose completion is uncertain. Keep the existing local Ollama choice and reusable extraction/indexing work.

Verify restart recovery after acceptance, duplicate delivery, lease expiry, stale callbacks, simultaneous revisions, deletion during inference, preserved notes and account isolation when these boundaries are implemented. The archive provides no automated tests for these guarantees. [Flask background-task guidance](https://flask.palletsprojects.com/en/stable/patterns/celery/) illustrates another-process task execution; it does not make a particular queue framework mandatory for Confoli.
