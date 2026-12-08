# Recall styling patterns

## Source evidence

Static review on 2026-10-18 of the user-supplied `build-to-great-recall_without-docs` reference. Paths below are relative to that source tree. Tailwind and `@tailwindcss/postcss` are declared as `^4`, locked to `4.3.3`; this does not select Confoli's installed version.

| Source | Pattern |
| --- | --- |
| `postcss.config.mjs` | Registers `@tailwindcss/postcss`. |
| `app/globals.css` | Starts with `@import "tailwindcss"`; defines plain `:root` `--recall-*` custom properties. No `@theme` block is present. |
| `app/globals.css` | Tokens cover page/surface/text/border/accent, source highlighting, success/warning/danger, reading widths, type sizes and shadows. Hero/title sizes use `clamp()`. |
| `app/globals.css`, `components/recall/pdf-dropzone.tsx` | Reusable control/type classes combine with utility-based layout and responsive variants. |
| `components/recall/source-evidence.tsx` | CSS variables appear in arbitrary values such as `border-[color:var(--recall-accent-border)]`; excerpts use `whitespace-pre-wrap` and `break-words`. |
| `app/globals.css` | Focus-visible, disabled, dialog-backdrop, responsive, and reduced-motion rules are explicit. |

The reference uses custom controls. It does not provide a shadcn/ui setup to copy.

## Apply the approach

1. Check Confoli's actual manifest and CSS entry point. For Tailwind 4, keep the CSS import/PostCSS conventions compatible with that installation. Do not add a Tailwind 3 JavaScript configuration or `@tailwind` directives merely because an older example uses them.
2. Name tokens by purpose. Maintain one mapping for colours and surfaces across collection, source, reference, and change views. When implementing Confoli's selected shadcn/ui components, map their `background`, `foreground`, `border`, `primary`, `ring`, and related tokens to that system using the generated setup's supported syntax.
3. Use utilities for local layout, spacing, wrapping and responsive behavior. Introduce shared classes/components for stable repeated controls; do not copy the entire reference stylesheet or its brand names into Confoli.
4. Keep a comfortable reading width with room for citations and long passages. Let status and conflict labels explain their meaning in text.
5. Verify focus visibility, keyboard operation, disabled controls, narrow screens, zoom, long URLs and reduced motion in the actual rendered UI. Static inspection cannot establish contrast or browser layout correctness.

[Official Tailwind Next.js installation guidance](https://tailwindcss.com/docs/installation/framework-guides/nextjs) is version-sensitive. Check it against the package actually selected for Confoli.
