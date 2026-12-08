# Recall TypeScript and contract patterns

Static review on 2026-10-18 of the user-supplied `build-to-great-recall_without-docs` reference. Paths below are relative to that source tree. The lockfile records TypeScript `5.9.3` and Zod `4.4.3`; these are reference versions, not installed Confoli dependencies.

## Source map

| Source | Observed pattern | Reuse |
| --- | --- | --- |
| `tsconfig.json` | `strict`, `noEmit`, bundler module resolution, isolated modules, React JSX, Next plugin, `@/*` alias | Make strict checking a declared package check. Keep compiler, bundler, test aliases and actual directory structure consistent. |
| `lib/workflow/state.ts` | Readonly state variants discriminated by `step`; constants with `as const`; `satisfies` checks without discarding inference | Express legal states and derive literal unions. Keep resources such as file handles/controllers out of serializable domain records. |
| `lib/workflow/reducer.ts` | Actions discriminated by `type`, separate transition logic and guards | Test real transition invariants without rendering components. Use Confoli's save/job/reference states rather than the study workflow's steps. |
| `lib/ai/contracts.ts` | Zod strict objects, bounded collections/text, discriminated results, cross-field refinements, inferred schema output types | Validate untrusted API/model boundaries and consistency between fields; keep Zod and the selected Pydantic Python wire contracts aligned. |
| `lib/ai/generate-activity-client.ts` | JSON first treated as unknown, `safeParse`, injectable fetch/clock/IDs and typed results | Distinguish transport failure, rejected/invalid response, and valid application results. Keep transformations after validation. |
| `tests/unit/app-shell.test.tsx` | Typed fixtures and injected factories | Make IDs/time deterministic and assert behavior rather than implementation-shaped snapshots. |

## Confoli adaptation

Use separate states for an original accepted for storage, an item queued/processing, a failed stage with a retry path, and a successfully updated reference. An unchanged successful reference may coexist with pending new sources. Do not force unrelated items into a selected topic just to satisfy a copied workflow type.

Schema checks should preserve source/version/passage identifiers, location information, query scope and revision identity. Validate identifier uniqueness, usable locations, bounds, ordering or allowed transitions where the contract requires them. An excerpt existing and a citation ID resolving are necessary structural checks, not proof that generated wording follows from the source.

Where schema versions are needed, document compatibility and migration handling separately from prompt/model metadata. Avoid copying the reference's historical contracts and legacy feature versions into the MVP. Do not add non-null assertions or casts to conceal an unhandled case. Make optional, nullable, empty and unavailable states intentional.

For changed boundaries, exercise malformed JSON, missing or unexpected fields, unsupported variants/versions, invalid source IDs, typed error mapping and out-of-order responses as applicable. A model call is unnecessary to test those client contracts.

Official guidance: [TypeScript strict mode](https://www.typescriptlang.org/tsconfig/strict.html), [Zod parsing and inferred types](https://zod.dev/basics).
