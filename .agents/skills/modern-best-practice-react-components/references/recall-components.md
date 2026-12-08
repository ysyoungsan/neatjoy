# Recall React component patterns

Static review on 2026-10-18 of the user-supplied `build-to-great-recall_without-docs` reference. Paths below are relative to that tree. React and React DOM are declared and locked to `19.2.8`; do not treat that as a Confoli installation claim.

## Source map

| Source | Observed pattern |
| --- | --- |
| `components/recall/recall-app.tsx` | Client composition entry point; `createRecallAppServices` assembles dependencies and passes services to the shell. |
| `components/recall/app-shell.tsx` | Typed service/resource/factory props, reducer-driven workflow, abort controllers, operation counters that guard late results, resource cleanup on unmount. |
| `lib/workflow/state.ts`, `lib/workflow/reducer.ts`, `lib/workflow/guards.ts`, `lib/workflow/commands.ts` | Pure state, transition, guard and command modules separate from JSX. |
| `components/recall/pdf-dropzone.tsx` | A focused file input component with typed callbacks and explicit guidance/status/error states. |
| `components/recall/source-evidence.tsx` | A focused evidence disclosure with typed props, location labels and escaped text rendering. |
| `tests/unit/app-shell.test.tsx` | Testing Library/user-event, injected dependencies, deterministic fixtures and mocked responses in jsdom. |

## Decisions for Confoli

- Reuse dependency seams and explicit state transitions. Do not copy the reference's study, practice, difficulty or quiz flow. Saving unrelated information must not require a common topic or user-selected purpose.
- The reference shell contains several thousand lines and many responsibilities. Treat it as a place to locate patterns, not a template for one Confoli component. Extract focused features/hooks when responsibilities and test needs justify it.
- For changing source/query scope or replacing a request, invalidate the previous operation before awaiting a new one. Abort requests where useful, then verify identity/scope before applying success, failure or final cleanup. A late failure must not overwrite a newer success or stop its loading state.
- Prefer effects for subscriptions, timers and resource ownership. Clean up the exact resource created by the effect. Avoid parallel copies of data that can be derived from current state.
- Present storage acceptance separately from background processing and reference revision status. Allow pending sources alongside the last successful reference; preserve user notes and corrections.
- Keep evidence visible even when some source links are stale or unavailable. The reference's `resolveEvidence` drops unresolved entries and warns only when none remain; Confoli should also explain partial unavailability rather than silently losing attribution.

Test relevant transitions and observable results: input saved while processing continues, one item fails without losing others, retry, a late result after switching scope, and an updated reference that retains personal notes. Use browser tests for actual focus, dialog behavior and layout when those flows exist. Do not port the reference's entire test suite or require live inference for component behavior.

[React effect guidance](https://react.dev/reference/react/useEffect) explains synchronization and cleanup; apply it to the installed React version and actual feature.
