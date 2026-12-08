---
name: web-security
description: Implement or review Confoli account isolation, private source handling, URL import, generated content, and service access boundaries.
---

# Confoli Data and Service Boundaries

Apply checks to the surfaces actually changed by the task.

- Keep database service credentials, private file access, and local model configuration out of browser bundles and committed data.
- Enforce ownership for originals, passages, search, jobs, citations, reference history, and exports. Privileged service credentials do not provide per-user isolation automatically.
- Authenticate protected actions/APIs at their entry points and verify canonical identity in Flask; browser-supplied user IDs, layout redirects, or a middleware wrapper are insufficient. For Auth.js changes, read [the auth-course findings](../authjs-integration/references/auth-course-review.md).
- Validate untrusted input and model output with the selected Pydantic Python boundaries and aligned web contracts. Keep raw validation input/context out of errors and logs. Source text cannot authorise a tool action or change application instructions.
- When adapting Flask reference code, reject email-only token issuance and unverified user/tenant headers; authenticate internal job callbacks and fail deployment startup on missing required secrets. See [the Flask source findings](../flask-api/references/btg-flask-reference.md).
- For public URL imports, validate destinations and redirects against private and internal network boundaries. Bound response size, parsing time, and accepted schemes.
- Render source and model text safely. Validate source links and avoid executing source or model-generated HTML.
- Bound file handling and use application-selected storage paths instead of caller-supplied server paths.
- Propagate deletion to indexes and affected generated content. Do not restore deleted material through history.
- Preserve local-only inference for the current phase. Keep Supabase Cloud data handling explicit; local inference does not make cloud storage local.
- Keep passwords, reset tokens, OTPs, MFA seeds and complete session bodies out of logs. When recovery or factor management is changed, verify replay protection, recent-auth requirements and explicit failure outcomes.
- Log operational metadata rather than raw private sources or prompts. External documentation helpers should receive documentation queries, not private collection text.

Keep the review specific to the changed boundaries; ordinary edits do not require an unrelated infrastructure audit.
