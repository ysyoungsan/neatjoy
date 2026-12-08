---
name: clean-typescript
description: Implement or refactor Confoli TypeScript contracts, request handling, and collection or processing state.
---

# Confoli TypeScript

Read [the Recall TypeScript patterns](references/recall-contracts.md) for source examples of strict configuration, Zod boundaries, and workflow types.

- Follow the actual TypeScript configuration with strict mode. Do not assume the proposed web package or scripts already exist, or copy every reference compiler option without a need.
- Treat external JSON as unknown until runtime validation; a type assertion is not validation. Return typed success/error variants rather than exposing provider or transport exceptions to presentation code.
- Align Zod contracts with the selected Pydantic Python models and documented wire contract. Check coercion, unknown fields, nullable versus omitted fields, bounds and safe error responses; use shared wire examples/contract checks where useful. Derive TypeScript types from schemas where practical; keep validation and transformations separate from presentation.
- Use discriminated unions for states/results with different legal data. Use `as const` and `satisfies` for fixtures and closed constants where they improve inference; do not cast around failed guards.
- Represent save, processing, reference-update, and failure states distinctly. Missing data is different from an empty result or a pending revision.
- Preserve source IDs, extraction versions, passage locations, revision identity, and query scope across API and UI boundaries. Check cross-field invariants and bounds as well as field types.
- Treat valid schema shape and resolvable citation IDs as structural checks; neither establishes that a claim is supported.
- Derive views from validated state rather than copying complete source or result records into independent stores. Keep compatibility versions distinct from model/prompt metadata when versions are needed.

Use declared type-check and Vitest commands when present. For changed API behavior, check invalid responses, stale updates, and error propagation as well as success, with deterministic fetch/ID/time seams where useful.
