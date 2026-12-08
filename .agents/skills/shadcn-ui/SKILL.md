---
name: shadcn-ui
description: Implement or adapt Confoli shadcn/ui components, variants, theme tokens, and accessible forms using the actual generated component code.
---

# Confoli shadcn/ui

Inspect the actual package manifest, `components.json`, CSS entry point, aliases, and existing `components/ui` files. Read [the auth-course UI reference](references/auth-course-ui.md) when adapting the supplied archive. Its Radix/React 18/Tailwind 3 patterns are source examples, not Confoli version pins.

- Treat generated components as application-owned source. Reuse and adapt existing controls; review CLI output and preserve local changes instead of overwriting the whole component directory.
- Match the installed primitive library and component generation. Do not mix Radix `Slot`/`asChild` conventions with another primitive's composition API without checking it.
- Reuse `cn`, component variants and semantic tokens. Keep `tailwind-merge` compatible with the installed Tailwind version; do not copy the archive's Tailwind 3 configuration into a Tailwind 4 app.
- Keep client boundaries around interactive controls and form context. Preserve typed props, refs, event handlers and accessibility attributes when wrapping primitives.
- Use the installed form approach. If React Hook Form is selected, keep schema-derived types, compatible Zod resolvers, default values and field-level errors; simple forms need not acquire a form library.
- Preserve label/control/description/error IDs. Field-scoped message helpers belong inside their field context; show form-wide server errors in a separate accessible region. Client validation supplements server validation.
- Specify button types inside forms. Keep navigation as links and avoid nested interactive elements when composing controls.
- Show pending state, prevent duplicate submissions and handle thrown failures. Change visible account/job state only after an explicit successful response. Keep important errors and save status inline rather than solely in transient toasts.
- For account inputs, support autofill and password managers with suitable autocomplete attributes. Give OTP inputs an accessible name and guidance if that feature is in scope.
- Adapt widths and content to Confoli's collection/source/reference flows. Do not inherit the course's account features or fixed-width cards as product requirements.

Run declared type/lint/component checks for the change. Verify keyboard focus, error announcements, narrow layouts and material native interactions in a browser when implemented; generated components alone do not establish accessibility.
