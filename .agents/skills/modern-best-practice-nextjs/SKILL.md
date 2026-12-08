---
name: modern-best-practice-nextjs
description: Implement Confoli Next.js App Router routes, server and client boundaries, caching, and communication with the Flask API.
---

# Confoli Next.js Boundaries

Read [confoli-requirements.md](../../../docs/confoli-requirements.md) and the actual package manifest. For concrete source examples and the version snapshot, read [the Recall frontend reference](references/recall-frontend.md). That snapshot does not select or install Confoli dependencies.

- In the App Router, keep pages and layouts server components by default. Place `"use client"` at interactive boundaries; imports below that boundary join the client module graph.
- Keep route entry points small. Compose services separately and use `server-only` for modules that must not enter client bundles. Keep service credentials and internal addresses server-side.
- Pass serializable data across server/client boundaries. Inject functions and services within the appropriate runtime rather than passing server-owned service objects as client props.
- Use Flask for consolidation, account-scoped application operations, jobs, and revisions. Next.js may provide a web-facing proxy or session boundary without duplicating domain rules.
- Keep contracts usable by the future React Native client; avoid making the Python API depend on Next.js-only request state.
- Select explicit caching for private collection data, job status, reference revisions, and answers so users see current authorised state. Keep authenticated data out of shared static output and public metadata.
- Use the installed framework version for fonts, metadata, route APIs, and flat ESLint configuration. Do not copy version-specific configuration flags without checking their purpose.
- shadcn/ui is selected; inspect the actual generated component set. Keep collection queries and persistence in the Flask/Python backend, which uses SQLAlchemy 2, psycopg 3 and Alembic; Next.js calls the backend API. Read [the data-access skill](../sqlalchemy-data-access/SKILL.md) for a cross-boundary persistence change. Auth.js and a form library remain unselected unless separately chosen.
- For Auth.js work, read [the auth-course integration review](../authjs-integration/references/auth-course-review.md). Authenticate protected Server Actions and APIs at their own entry points; a page layout redirect or middleware/proxy export is insufficient. Use the target version's runtime and routing conventions.
- Use official framework documentation for version-sensitive APIs. Documented helper tools are optional.

Run declared checks from the owning package. Build when routing, configuration, dependency, or deployment changes warrant it; do not assume root npm scripts exist. Separate ordinary checks from live model evaluations.
