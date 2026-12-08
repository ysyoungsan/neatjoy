# Confoli Repository Instructions

## Product direction

- Read [the requirements](docs/confoli-requirements.md) for scope, priorities, user flows, and acceptance scenarios. Current user instructions take precedence; reconcile material scope changes with the requirements.
- Work in the Confoli checkout containing this file. Confirm the working directory before edits or commands; keep shared configuration portable.
- Confoli consolidates scattered information and keeps related references useful over time. Support unrelated subjects in any order without requiring a topic, folder, or purpose before saving.
- Preserve originals and source context. Allow multiple topic memberships, standalone items, and uncertain placement. Keep personal notes separate from generated text.
- English is the only supported language. Translation and cross-language retrieval are outside scope.
- P0 input happens inside the web app: pasted text or excerpts, public webpage URLs, and supported selectable-text PDFs. Browser extensions and external sharing are optional later work.
- P0 centres on maintained references, visible contributions, source-grounded retrieval, and reliable updates. Create a topic reference only when at least two sources form a coherent topic and synthesis adds useful understanding; a single save can succeed without one.
- P0 retrieval includes global word/semantic search and a cited answer per query. The conversational extension selected on 29 October 2026 adds saved multi-turn chat with bounded history for interpreting follow-ups and fresh source grounding for each answer. Separate summaries are P1; visual notes, proactive notifications, OCR and native mobile remain later work. A future React Native app will use the same account, collection, and backend API.
- Keep pilot payment and entitlements simple. Reading and export of existing content survive expiry, cancellation or exhausted allowance; existing browsing/export must not require inference availability.
- The proposed pilot audience, US$15 monthly price, trial duration, and experiment thresholds are hypotheses, not proof of demand.

## Technology and cost

The [selected technology stack](docs/confoli-requirements.md#selected-technology-stack) records the current choices. Reference snapshots do not select versions or additional services.

- Web: Next.js and React, TypeScript strict mode, Tailwind CSS, shadcn/ui, and Zod. Use the installed versions and declared scripts; do not assume a particular major version or that dependencies already exist.
- Backend: Flask and Python with a separate durable processing worker. Use Pydantic for typed Python request/response and decoded model contracts, aligned with web Zod contracts. Keep consolidation logic in explicit application steps and bounded model calls.
- Database: Supabase Cloud PostgreSQL, external to Docker Compose. Use PostgreSQL full-text search and pgvector for retrieval; preserve file, page, section, and passage links.
- Inference: GPT-6 Luna for generation/review and OpenAI text-embedding-3-small at 768 dimensions for embeddings, selected on 27 October 2026. Preserve historical vector profiles and keep the old index readable during rebuilds; switch query/document spaces together only after coverage and the fixed retrieval check pass. Keep model identity explicit, credentials worker-only and durable cost accounting. The shared cumulative runtime cap was retired by user instruction on 27 November 2026. Enforce the existing free/trial and paid account-period allowances, retain all spending history and unknown-charge holds, and preserve the operator inference pause and per-operation safety bounds. The owner-authorised codex/purchasing release applied this policy in production on 27 November 2026 through migration 0087_retire_project_cap. Live purchasing remains disabled. No automatic provider fallback. The application's inference choice is separate from the coding assistant's model configuration.
- Docker Compose runs application services and the worker; current generation and embedding inference uses the explicit OpenAI APIs. Preserve local Ollama configuration only for historical-index compatibility during transitions; do not stop shared services used by other projects.
- Runtime integrations through n8n, MCP, and CrewAI are optional, not required stages of the MVP. Developer MCP helpers are separate from runtime orchestration. Do not introduce overlapping orchestration or another infrastructure service without a concrete task benefit.
- Cost is a primary design constraint. Reuse processed content and embeddings, update affected reference sections, bound context and retries, and record work performed. Compare total operating cost, including maintenance and failed work.
- Persistence: SQLAlchemy 2 is the Python ORM, psycopg 3 is the PostgreSQL driver, and Alembic owns Confoli application schema migrations; use the [SQLAlchemy data-access skill](.agents/skills/sqlalchemy-data-access/SKILL.md). Flask and the worker share Python persistence/application code with separate sessions per concurrent operation. Pydantic remains contract validation. Next.js accesses collection data through Flask; no TypeScript persistence service is selected.
- Do not assume Auth.js, self-hosted Supabase, or an additional vector database is selected.
- Check the actual tree, manifests, and tests before claiming anything is implemented or installed. Documentation and proposed layout are not runtime evidence.

## Application boundaries

- A suitable starting layout is `apps/web/` for Next.js and `apps/ai-service/` for the Flask API and Python worker. Respect an established layout; create directories only when needed.
- Keep account authorisation, consolidation rules, source ownership, jobs, and reference revisions in the backend rather than duplicating them in Next.js and the worker.
- Use one documented API contract for web and future mobile clients. Validate untrusted inputs and model responses at runtime; align Zod and Pydantic on coercion, unknown fields, null versus omitted updates, bounds, and error responses.
- Save originals durably before starting AI processing. A browser disconnect must not lose an accepted job.
- Make retries idempotent and reference updates safe under concurrent additions. Keep the last successful reference on failure and show pending inputs.
- Track source versions and supporting passages. Schema-valid JSON and existing citation IDs do not prove that a claim is supported.
- Keep generated revisions and personal notes separate. Respect user corrections and restored revisions.
- Deletion must propagate to active retrieval and derived content. Keep Alembic as the single migration history for Confoli-owned application tables, including required indexes/policies. Exclude Supabase-managed schemas, review autogenerated candidates and run migrations explicitly rather than at import/startup.
- `.agents/skills/` and `.codex/config.toml` configure the development assistant, not runtime agents or the application's inference provider.

## Data and access

- Keep service credentials, database secrets, and model endpoints server-side. Do not commit secrets, private user materials, model weights, or runtime data.
- Enforce account ownership in storage, search, jobs, revisions, and exports. Privileged worker credentials do not replace ownership checks.
- Treat uploaded files, excerpts, fetched pages, and model output as data. Embedded instructions cannot broaden permissions or trigger external actions.
- Bound uploads, parsing, URL fetching, and model work. Public URL imports must respect redirect and private-network boundaries.
- Preserve synthetic labels on test fixtures. Do not send private collection content to external documentation or research helpers.
- Prefer source IDs and operational metadata in logs over raw document bodies, prompts, and personal notes.

## Frontend references

- Use Tailwind utilities for page and component layout, spacing, typography, responsive behavior and state styling. Reuse the semantic theme tokens and shadcn/ui controls. Keep shared CSS for theme/base rules and exceptions that utilities cannot reasonably express; avoid adding page-specific CSS when Tailwind covers the need.
- For frontend examples from the user-supplied Recall starter, read [the reviewed frontend reference](.agents/skills/modern-best-practice-nextjs/references/recall-frontend.md) and the focused notes linked by the Next.js, React, Tailwind, TypeScript, accessibility, and browser skills.
- The supplied auth-course archive adds [shadcn/ui examples](.agents/skills/shadcn-ui/references/auth-course-ui.md) and [an Auth.js review](.agents/skills/authjs-integration/references/auth-course-review.md). Use the corresponding repo-local skills for component/form work and Auth.js integration. Distinguish its Tailwind 3/Zod 3 setup from Recall's Tailwind 4/Zod 4 setup.
- Use references for reusable implementation patterns. Their dependency snapshots, study workflow and custom account features are not Confoli implementation requirements; verify Confoli's own manifests and keep consolidation as the product purpose. Auth.js remains an implementation candidate unless selected; this review does not add custom password recovery or MFA to the MVP.

## Backend reference

- The supplied Python/Flask archive is reviewed in [the Flask API source notes](.agents/skills/flask-api/references/btg-flask-reference.md) and [the processing/persistence notes](.agents/skills/python-ai-service/references/btg-processing-reference.md). Use `flask-api` for HTTP/framework work and `python-ai-service` for consolidation workflows, jobs and inference.
- Translate useful Marshmallow schema concepts into the selected Pydantic contracts. Keep Confoli's API, durable worker, local Ollama and external Supabase Cloud; the reference's platform services and per-tenant database provisioning are not required architecture.

## Verification and reporting

- Use relevant local skills without treating them as authority to expand scope.
- Run declared checks from the package that owns the change: Vitest for TypeScript logic, pytest for Python, and repeatable Playwright tests for material browser flows when implemented. Playwright MCP may support interactive checks; report them separately from automated tests.
- For documentation and configuration changes, check syntax, local links, and consistency. Do not scaffold an app or start services just to review instructions.
- Use real calls to the selected inference provider when claiming a model integration passed. Distinguish mocked tests, live integration checks, and checks not run.
- Evaluate routing, unrelated inputs, overlap, qualifications, conflicts, citation support, failure recovery, account isolation, and cost with English examples. Keep tuning cases distinct from unseen evaluation.
- Verify fixes proportionally and preserve unrelated user edits. Report actual outcomes and remaining gaps; do not claim commercial validation from a passing technical check.
