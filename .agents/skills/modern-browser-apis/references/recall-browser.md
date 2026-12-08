# Recall browser interaction patterns

Static review on 2026-10-18 of the user-supplied `build-to-great-recall_without-docs` reference. Paths below are relative to that tree.

| Source | Observed pattern | Application to Confoli |
| --- | --- | --- |
| `lib/ai/generate-activity-client.ts` | Injectable fetch, relative route, JSON POST, `cache: "no-store"`, optional abort signal and validated response variants | Use explicit, testable clients for saving, status and query behavior. Keep private responses out of shared caches. |
| `components/recall/app-shell.tsx` | Abort controllers, incrementing operation identities and cleanup of owned resources | Guard both completion and cleanup against stale scope. Stop polling/unsubscribe when leaving a view without pretending accepted jobs were cancelled. |
| `components/recall/pdf-dropzone.tsx` | Resets input value after reading selected files | Allow retrying the same file. Treat client limits and `accept` as guidance; validate on the backend. |
| `components/recall/discard-confirmation-dialog.tsx` | Feature checks for native dialog methods and focus restoration | Test native behavior in a real browser. Do not equate a jsdom fallback with working browser modality. |

Adapt file selection to Confoli's declared supported formats and input behavior. Do not inherit the reference's single-file limits or assume that multiple unrelated additions must share a topic. Keep each accepted original and its status understandable.

For a status request, retain durable item/job identity and ignore a response for a previous item or scope. When retrying, preserve the accepted original and use the backend's idempotency semantics. A client timeout, abort or tab close cannot establish what happened to server-side work; recover status when possible.

Exercise same-file selection after failure, drag/drop and picker alternatives, scope changes while requests are pending, malformed responses, interrupted status checks and reconnect behavior as relevant. Use deterministic fetch/clock/ID seams for ordinary tests; use Playwright for browser-specific interactions when implemented. This reference does not supply a Playwright dependency or configuration.
