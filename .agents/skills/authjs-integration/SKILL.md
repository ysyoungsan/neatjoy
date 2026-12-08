---
name: authjs-integration
description: Implement or review Auth.js authentication, sessions, and account flows when Auth.js is selected or the supplied auth-course reference is being adapted.
---

# Confoli Auth.js Integration

Read the actual manifest and identity configuration, then [the auth-course review](references/auth-course-review.md) when using the supplied archive. Creating this skill does not select Auth.js, Credentials, custom password recovery or MFA for Confoli. Preserve the current product scope and authentication decision.

- Match the installed Auth.js/Next.js versions. Centralize config and exported helpers, expose the supported handlers, and use version-compatible server/client entry points. The archive's v5 beta is a reference snapshot, not an upgrade target.
- Make the session strategy explicit and compatible with the chosen provider/adapter. Extend Session/User/JWT types where needed and check missing/invalid identity claims at runtime; avoid casts or non-null assertions as proof of identity.
- Authenticate and authorize each protected mutation/data entry point, including Server Actions and Flask APIs. Layout redirects, route-group names and a middleware/proxy export alone are not ownership checks.
- Document one canonical account mapping and how Flask verifies identity. Do not trust caller-supplied user IDs or assume an Auth.js cookie is a Supabase access token. Keep the web and future mobile API contract usable with the chosen identity mechanism.
- Keep Auth.js secrets and service credentials server-side. Retain supported cookie, origin/CSRF and redirect protections; do not invent a parallel session protocol merely to connect the services.
- If Credentials is chosen, validate inside `authorize` as well as at action boundaries. Centralize password/factor checks, enforce bounded attempts and return safe failures. Credentials does not supply registration, password storage, recovery or MFA for the application.
- Handle expected Auth.js errors separately from framework redirects and unexpected failures. Return explicit application outcomes; do not silently convert a thrown failure or an absent result into success.
- For custom recovery or MFA work, read the conditional safeguards in the reference review. Keep reset tokens, OTPs, factor seeds and session bodies out of logs. Sensitive factor changes need recent verification or an explicitly designed recovery path.
- Python collection persistence uses SQLAlchemy 2 and psycopg 3, with Alembic for application migrations. This does not select an Auth.js adapter. If an auth provider needs separate persistence, document its runtime/schema ownership and session compatibility; do not move collection writes into Next.js or add another ORM just to reproduce the course.
- Keep identity/storage migrations owned and consistent with Supabase Cloud. The course's Neon/Drizzle tables are source examples, not an additional required database or ORM.

Test the changed boundary: unauthenticated/expired sessions, cross-account access, malformed credentials, expected auth errors, redirects and confirmed success. For recovery/MFA changes, include replay/concurrency/failure cases. Use local/test services and synthetic accounts; distinguish mocks from actual provider checks.
