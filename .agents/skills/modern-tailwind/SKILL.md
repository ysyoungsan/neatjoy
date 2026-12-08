---
name: modern-tailwind
description: Style Confoli collection, source, reference, and change interfaces using the project's actual Tailwind and shadcn setup.
---

# Confoli Tailwind Styling

Inspect the package manifest, CSS entry point, and existing tokens before editing. Tailwind CSS and shadcn/ui are selected; no installed major version or generated component set is assumed. Read [the Recall styling patterns](references/recall-styling.md) for its Tailwind 4 setup and [the auth-course UI patterns](../shadcn-ui/references/auth-course-ui.md) for its Tailwind 3/shadcn setup. Keep these version-specific examples distinct.

- Follow the installed Tailwind version without mixing configuration conventions. The Recall reference demonstrates Tailwind 4 through its PostCSS plugin and CSS import.
- Define and reuse semantic colour, surface, type, spacing, and reading-width tokens. Compose layout with utilities and extract repeated control styles only when repetition warrants it.
- Plain CSS custom properties are not automatically named Tailwind utilities. Use the project's supported arbitrary-value syntax or deliberate theme mappings.
- When adding shadcn/ui components, map their semantic tokens to Confoli's palette and reuse suitable controls. Do not introduce a parallel design system. The auth-course archive supplies shadcn source examples; the earlier Recall reference does not. Check the actual generated components and compatible class-merging dependency.
- Prioritise readable input, source passages, reference sections, and change explanations. Use fluid sizes and responsive reading widths rather than copying Recall's branding or fixed dimensions.
- Make uncertainty, pending processing, conflicts, and errors identifiable without colour alone. Preserve visible focus, disabled states, and reduced-motion behavior.
- Handle long titles and URLs without clipping on narrow layouts or at high zoom. Keep composition focused on information reuse; avoid decorative layers and nested containers that obscure evidence.

Inspect relevant desktop and mobile web layouts when implemented. Report visual verification only when performed.
