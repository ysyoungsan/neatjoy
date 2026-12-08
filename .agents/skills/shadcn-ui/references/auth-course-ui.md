# Auth-course shadcn/ui reference

## Provenance and version boundary

Reviewed statically on 2026-10-18 from `C:/Users/ysson/Downloads/next-auth-course-wip-main.zip`. Paths below are entries beneath `next-auth-course-wip-main/` inside the archive, not files implemented in Confoli. No archive code, package scripts, database operations or emails were executed.

The manifest/lockfile records React `18.3.1`, Tailwind `3.4.7`, React Hook Form `7.52.1`, resolvers `3.9.0`, Zod `3.23.8`, `tailwind-merge` `2.4.0`, and class-variance-authority `0.7.0`. `components.json` selects the `default` style, TypeScript, RSC support, slate base colour and CSS variables, with `@/components` and `@/lib/utils` aliases.

This supplies the shadcn examples missing from the earlier Recall reference. Recall demonstrates Tailwind 4; this archive demonstrates Tailwind 3. Keep each configuration internally consistent. Neither source installs or selects Confoli's dependencies.

## Reusable source patterns

| Archive entry | Pattern to reuse |
| --- | --- |
| `lib/utils.ts` | `cn` combines `clsx` and `twMerge` for conditional classes and utility conflict resolution. |
| `components/ui/button.tsx` | Typed `cva` variants/sizes; optional Radix `Slot` composition; prop/ref forwarding and semantic colour classes. |
| `components/ui/input.tsx`, `components/ui/label.tsx` | Native input semantics and typed wrappers with focus/disabled styles and forwarded props. |
| `components/ui/form.tsx` | React Hook Form controller/context, `useId`, connected label/control/help/error IDs and invalid state. |
| `app/(logged-out)/login/page.tsx` | Schema-derived form values, Zod resolver, default values, field feedback and a submitting fieldset. |
| `tailwind.config.ts`, `app/globals.css`, `postcss.config.mjs` | Tailwind 3 directives/PostCSS plugin and explicit HSL custom-property mappings for semantic utilities, including dark tokens. |
| `components/ui/toaster.tsx`, `app/layout.tsx` | A client notification host composed into a server root layout. |

The archive contains copied shadcn-style component source; there is no single shadcn runtime package version to infer. Read those local files before adapting behavior.

## Corrections to make when adapting

- The login page renders a root error with `FormMessage` outside `FormField` (lines 147-150). The helper reads field/item context; use an independent form-wide alert/status region and keep field helpers inside their providers.
- The two-factor settings form's Cancel button lacks `type="button"` inside a form (`app/(logged-in)/my-account/two-factor-auth-form/index.tsx`, line 125). The generated Button does not supply a default type, so HTML submit behavior applies. Explicit button types prevent unintended activation requests.
- The same form ignores the result of `disable2fa` before showing success (lines 61-67). Require an explicit successful result and handle rejection, expired sessions and retry before updating local state. Apply pending/error handling to both ordinary and OTP submissions.
- Fixed `w-[350px]` cards and OTP slots need responsive review. Keep readable widths without overflowing narrow screens. Use suitable `email`, `current-password`, `new-password` and `one-time-code` autocomplete values when those fields exist.
- Keep the archive's `useToast`/Radix toast generation coherent if adapting it. Current templates can use different primitives and APIs; introducing another notification library is a separate implementation decision.

For Tailwind 4, inspect the generated setup's CSS theme mappings, colour value format, PostCSS plugin and compatible class-merging package together. Avoid combining HSL-channel variables with mappings that expect complete colour values. Review local changes before regenerating components. See [shadcn components configuration](https://ui.shadcn.com/docs/components-json), [Tailwind 4 guidance](https://ui.shadcn.com/docs/tailwind-v4), and [tailwind-merge compatibility](https://github.com/dcastil/tailwind-merge).

The archive declares no typecheck/test scripts, Vitest or Playwright setup. Its `next lint` script and Next/ESLint version combination need checking against the actual target package. Component generation and static inspection do not establish that build, accessibility or browser tests pass.
