# Confoli Source and Processing Conventions

These conventions support the requirements in [confoli-requirements.md](../../../../docs/confoli-requirements.md). Follow the selected technology stack and actual manifests. SQLAlchemy 2, psycopg 3 and Alembic are selected for persistence. Concrete tables, connection/session configuration and model identities remain implementation work; the relationships below describe required behaviour.

## Originals and source locations

Preserve uploaded bytes or submitted text, URL identity, saved date, and available source metadata. A webpage import stores a dated extraction, not a promise of a full website archive or live synchronisation.

Give each extraction a stable version. Each indexed passage links to its source item, extraction version, and available page, section, or character location. Chunking and normalisation must preserve a path back to the original evidence. Missing authors, dates, and context stay missing.

A saved but unreadable item remains accessible with accurate status. Unsupported-language input is labelled rather than silently treated as processed English evidence.

## Organisation and synthesis

Store topic membership separately from originals so one source can belong to multiple topics without copying it. Standalone and unresolved placement are valid and remain searchable once readable.

A reference revision records supporting source versions, changes to generated sections, its trigger, and incorporation state. Preserve relevant qualifications and differing claims. Overlap alone does not require another generated revision.

Keep personal notes and explicit corrections separate from generated sections. Restoring a revision records a user choice and must not immediately reapply the undone contribution.

## Durable processing and concurrency

Flask and the worker share SQLAlchemy 2 repositories using psycopg 3 against Supabase Cloud PostgreSQL. Use independent sessions for concurrent operations, with explicit transaction ownership in application code. Keep application schema/index/policy changes in the Alembic history and exclude Supabase-managed objects. Pydantic validates the wire/model contract rather than replacing the ORM. Next.js uses Flask APIs; HTTP/model calls are outside database transactions.

An accepted save and its processing request need a recoverable handoff. A transactional enqueue or durable outbox can implement this; a write followed by an untracked in-memory task cannot.

Give jobs stable identities and enforce uniqueness where needed. Queue redelivery must not create duplicate durable items or reference revisions, or accidentally consume a customer's allowance or payment twice. Keep customer entitlements distinct from internal processing measurements: record each real failed, retried or ambiguous model attempt once as work performed, while reusing completed stages and bounding retries. Exactly-once inference is not guaranteed when a response is lost. Atomically claim jobs, recover expired leases, and reject updates from stale attempts.

Use revision checks or equivalent locking when committing reference updates. Two imports must not overwrite each other's contributions. Retain the previous successful reference when an update fails and expose pending inputs.

## Retrieval and deletion

Store account ownership on records and enforce it during retrieval, joins, and citation validation. Filter by account and explicit query scope before evidence reaches the model.

Full-text and vector indexes point to source versions and locations. Use the same embedding model and configuration for indexed text and queries; a change may require reindexing.

Deleting a source must remove it from active retrieval and invalidate affected derived claims and historical views according to the deletion contract. Retain a derived claim only when remaining evidence supports it. A revision restore must not resurrect deleted content. Conditional worker commits must also reject deleted or replaced inputs; a late upsert must not clear a deletion tombstone.

## Cost and evaluation

Reuse unchanged extraction and embeddings. Retrieve relevant passages rather than repeatedly sending the entire collection. Track each job's model identity, input/output usage when available, retry work, and latency without logging private text.

Test repeated, conflicting, and unrelated additions as separate cases. Validate source support and correction effort with held-out English examples. Mechanical schema checks, source-ID checks, and semantic evaluation answer different questions.
