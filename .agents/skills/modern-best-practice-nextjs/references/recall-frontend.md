# Reviewed Recall frontend reference

## Scope and provenance

Reviewed on 2026-10-18 from the user-supplied `build-to-great-recall_without-docs` tree at `C:/YS_/Projects_Docs/refs_starter/build-to-great-recall_without-docs`. Paths below are relative to that reference tree, not Confoli. This is the supplied starter project, not a review of the commercial Recall service.

This note covers frontend framework, styling, contracts, and verification patterns. The review was static: no reference scripts, dependencies, application services, or model evaluations were run.

## Version and tooling evidence

`package.json` and `package-lock.json` record the following snapshot. These are declared or locked dependencies, not evidence of installed packages or Confoli version choices.

| Tool | Manifest | Lockfile |
| --- | --- | --- |
| Next.js | `16.3.5` | `16.3.5` |
| React / React DOM | `19.2.8` | `19.2.8` |
| Tailwind / Tailwind PostCSS | `^4` | `4.3.3` |
| TypeScript | `^5` | `5.9.3` |
| Zod | `^4.4.3` | `4.4.3` |
| Vitest | `^4.1.10` | `4.1.10` |
| ESLint | `^9` | `9.39.5` |

The manifest requires Node `>=22.13.0`. It declares `lint` (`eslint`), `typecheck` (`tsc --noEmit`), `test` (`vitest run`), and `build` (`next build`). Use commands from the package that actually owns Confoli's implementation when it exists.

The supplied reference has no declared shadcn/ui setup, generated component configuration (`components.json`), or Playwright dependency/configuration. Confoli selects shadcn/ui and browser verification through Playwright, with optional interactive Playwright MCP checks; do not claim they are demonstrated or installed by this source.

## Source map and reuse

| Source | Observed pattern | Application to Confoli |
| --- | --- | --- |
| `app/layout.tsx`, `app/page.tsx` | Server layout and small server page; typed metadata, `next/font`, global CSS | Keep the server shell separate from interactive collection UI. Use Confoli metadata and exclude private content from public metadata. |
| `components/recall/recall-app.tsx` | Explicit client boundary; a service factory composes dependencies before rendering the shell | Use a clear composition boundary. Inject client-owned dependencies where useful for testing; do not serialize service functions from a server component. |
| `app/api/generate-activity/route.ts`, `lib/ai/generate-activity-handler.ts` | Exported route delegates to a handler with explicit request/response behavior | Keep any Next.js web-facing adapter focused on transport/session concerns. Confoli domain operations remain in its Python API. |
| `lib/ai/generate-activity-client.ts` | Injectable fetch, request identifiers and clock; JSON parsed as unknown; validated response; `cache: "no-store"`; abort signal | Reuse the boundary pattern for save/status/query clients. Confirm durable acceptance separately from a client request completing. |
| `lib/ai/generation-backend.ts` | `server-only` import protects a server module from client imports | Mark genuinely server-owned modules and inspect imports at client boundaries. |
| `eslint.config.mjs`, `tsconfig.json`, `next.config.ts` | Flat Next ESLint presets, strict TS, typed Next config | Use the installed package's compatible conventions. The reference is not a reason to copy every flag or dependency. |

## Verification boundaries

`vitest.config.mts` resolves `@` to the source root and excludes `tests/evaluation/**`. UI tests opt into jsdom with a per-file environment directive; `tests/integration/accessibility-review.test.tsx` adds axe checks. `vitest.ai-evaluation.config.mts` separately includes live evaluation files and disables file parallelism.

Keep ordinary frontend tests deterministic. Keep any live inference evaluation explicit, bounded, and separate from lint/typecheck/build/test. The reference's ordinary config uses `passWithNoTests: true`; a run that discovers no relevant tests is not evidence that a changed flow works. jsdom and axe do not establish real-browser focus, layout, dialog modality, or download behavior. Use Playwright for material Confoli browser journeys when implemented.

For boundary changes, check lint/typecheck and the applicable tests; build when relevant. Report which checks actually ran. This source review does not certify that the reference builds or passes its tests.

Framework guidance: [Next.js server and client components](https://nextjs.org/docs/app/getting-started/server-and-client-components), [Vitest environments](https://vitest.dev/guide/environment.html). Match version-sensitive guidance to Confoli's eventual installed versions.
