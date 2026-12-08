# NeatJoy repository instructions

## Product and scope

- Use the [NeatJoy specification](docs/spec.md) for product scope, agreed decisions, open questions, and acceptance scenarios. Confirm the working directory before running commands or editing files. Keep shared configuration portable.
- Build for a website-first residential bathroom-cleaning business in north-west Sydney, with one cleaner and one operating business. The proposed MVP includes one-off and recurring services, quotes, bookings, payments, customer communications, and owner review of exceptions.
- Treat ElevenAgents text and voice, advanced photo assessment, knowledge retrieval, and native mobile as expansion. Follow the spec's open decisions for customer authentication, payment and email providers, model selection, and scheduler integration.

## Repository layout

- `services/web/` is the Next.js site for customers and the owner. Use React, strict TypeScript, Tailwind CSS, shadcn/ui, and Zod. Match the package's declared versions and reuse its semantic theme tokens and UI components.
- `services/api/` is the Flask HTTP API and webhook entry point. Keep handlers thin and enforce customer and owner permissions in backend operations.
- `services/worker/` is the independently running Python Worker. It claims durable work and runs CrewAI TicketFlow and JobFlow.
- `packages/backend_core/` is the shared Python package for business operations, Pydantic contracts, and SQLAlchemy 2 data access with psycopg 3. Flask and the Worker share these operations. Alembic uses the same ORM metadata.
- `migrations/database/` owns the Alembic history for NeatJoy application objects. `infra/local/` holds the local development setup. Docker Compose runs the application services alongside a separate local Supabase CLI stack. Railway is the intended host for the API and Worker, with Supabase Cloud PostgreSQL external to the application deployment.
- `.agents/` and `.codex/` hold development tooling. Apply relevant local skills and check their project-specific guidance against the NeatJoy spec and actual manifests.

## Application boundaries

- Route web and future client business operations through Flask. Keep pricing, authorisation, appointment capacity, and payment decisions in backend operations and database constraints.
- Maintain one documented API contract. Align Zod and Pydantic validation on accepted types, unknown fields, omitted versus null updates, bounds, and error responses. Keep API contracts separate from ORM models and validate external provider and AI output before use.
- Persist the original request and durable work intent before acknowledging acceptance. Store one State per Ticket, pin the Workflow version per Job, and persist JobAttempt, StepRun, and JobOutput records so execution can recover after restart. PostgreSQL owns durable execution state.
- Make job recovery, payment callbacks, booking, and recurring appointment generation safe to retry. Verify and deduplicate provider events, use transactions and constraints for concurrent changes, and give each concurrent Python operation its own database session. Release transactions before waiting for external responses.
- Use OpenAI for approved Worker inference and route uncertain outcomes to the owner. Keep any n8n triggers or integrations on the same backend operations for scheduling and workflow progress.
- Use one reviewed Alembic history for application-owned tables, constraints, indexes, functions, and policies. Exclude Supabase-managed schemas. Apply migrations explicitly as a deployment operation.

## Data and verification

- Enforce customer and property access for bookings, payment information, and private photos. Use hosted payment collection. Keep database, storage, and provider credentials server-side and out of logs and Git. Keep local and test data separate from live customer data.
- Use Vitest for TypeScript logic and wire contracts, pytest for Python and isolated PostgreSQL integration checks, and Playwright for repeatable customer and owner journeys. Prioritise duplicate events, booking conflicts, recurring generation, recoverable Worker execution, and access isolation.
- Use provider sandboxes or mocks for routine tests and report live provider checks separately. For documentation changes, verify local links and consistency with the spec and current tree. Preserve unrelated user edits.
