---
name: modern-browser-apis
description: Implement Confoli browser requests, polling, file input, downloads, or cancellation behavior within the web app.
---

# Confoli Browser APIs

Read [the Recall browser interaction patterns](references/recall-browser.md) for request validation, stale-operation guards and file-input retry behavior.

- Use browser-only APIs from appropriate client code or user event handlers.
- Call browser-facing application routes; keep internal service addresses and credentials on the server. Validate response JSON and map failures to usable typed results.
- Handle failed requests and aborts explicitly. Aborting fetch does not prove a durable backend job stopped; show accepted storage/job identity independently.
- Clean up polling, streams, timers, and owned resources. Use operation/scope guards as well as aborts so stale results and cleanup cannot replace a newer view.
- Keep file input usable for same-file retry where appropriate. Browser `accept` and client checks aid feedback; backend type/size/parser limits remain authoritative.
- Use browser storage only with an intentional purpose and retention policy for private data.
- Implement portable exports with safe filenames, appropriate escaping, and object-URL cleanup.
- In-app paste, URL submission, and file upload cover P0 input. This skill does not require a browser extension, automatic clipboard reading, or external sharing.

Verify actual browser behavior affected by the change, including unsupported APIs and failures where relevant. Use component tests for state behavior and actual browser checks for native interactions.
