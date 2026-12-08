---
name: code-review
description: Review Confoli code or diffs for source loss, unsupported reference changes, access failures, retry defects, and scope or cost regressions.
---

# Confoli Code Review

Read the relevant [requirements](../../../docs/confoli-requirements.md) and actual implementation. Lead with actionable findings, severity, and file and line evidence.

Prioritise:

- Lost originals, broken source locations, or processing status that claims unread material was used.
- Unrelated information forced into a reference, missing conditions or conflicts, and citations that exist but do not support the claim.
- Generated updates overwriting personal notes, corrections, restored revisions, or concurrent contributions.
- Missing ownership checks, deletion propagation, or export access after subscription expiry.
- Accidental duplicate items, revisions, customer charges or allowance use on safe retries; lost jobs after restart, unbounded inference, untracked retry work, and unnecessary full-collection regeneration. Actual retried compute must remain visible in internal cost accounting.
- Missing Zod/Pydantic boundary validation or incompatible wire semantics, including coercion, unknown fields, omitted/null updates and unsafe errors.
- Hosted inference despite the current local-only choice, or optional frameworks and capture features entering P0 without a task need.
- UI states that confuse a durable save with completed processing or hide partial failures.

Distinguish demonstrated defects from preferences. Run proportional checks and report mocked, live, unavailable, and not-run checks accurately. A review alone does not require fixing code or publishing external comments; follow the user's requested scope.
