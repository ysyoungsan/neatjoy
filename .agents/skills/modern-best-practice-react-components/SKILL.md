---
name: modern-best-practice-react-components
description: Create or refactor Confoli React components for in-app input, collection browsing, reference changes, and processing feedback.
---

# Confoli React Components

Read [the Recall React patterns](references/recall-components.md) when following the supplied reference's service composition, reducer, asynchronous guards, and component tests.

- Keep input, source reading, topic references, changes, and processing feedback separable without abstracting every element. Use focused components/hooks instead of reproducing the reference's very large shell.
- Use typed props and a clear composition boundary. Inject fetch/services, clocks or IDs when they make behavior testable; avoid making every component depend on a global service container.
- Represent the request and job lifecycle explicitly. Distinguish confirmed storage from completed extraction or consolidation.
- Derive presentation from validated results; keep schema validation and service calls outside presentation-only components.
- Prevent stale responses from replacing newer state. Combine appropriate request aborts with operation/scope guards and clean up polling, subscriptions, timers and owned resources.
- Stopping client-side waiting does not imply cancellation of backend work. Reconnect to a persisted job's status when needed.
- Keep effects for external synchronization with matching cleanup; do not use effects to mirror derived values into state.
- Preserve personal notes during generated updates and refreshes. Keep original passages, user writing, and AI text visually distinguishable.
- Use a reducer when transitions warrant it, not as a mandatory pattern for every form. Put pure transitions in modules that can be tested independently.

Check meaningful success, partial failure, retry, stale completion, and later-update behavior. Prefer observable behavior over snapshots that repeat markup. jsdom tests do not replace browser checks of focus, dialogs, and responsive layout.
