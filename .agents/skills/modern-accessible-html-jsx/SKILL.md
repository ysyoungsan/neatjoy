---
name: modern-accessible-html-jsx
description: Build or review accessible Confoli input forms, source readers, references, changes, and asynchronous status feedback.
---

# Accessible Confoli HTML and JSX

Read [the Recall accessibility patterns](references/recall-accessibility.md) for labeled uploads, evidence disclosures, focus handling and verification limits.

- Label text, URL, and file inputs; use buttons for actions and links for sources. Use stable IDs such as React `useId` to connect labels, guidance and errors.
- Keep a real keyboard-operable file picker when supporting drag/drop. Associate errors with their input and set invalid state when appropriate.
- Announce save, processing, completion, and failure without repeatedly interrupting screen-reader users. Use status messages and alerts according to urgency.
- Preserve visible keyboard focus and explain unavailable actions without automatic focus jumps on every update. Dialogs need a name, deliberate initial focus, dismissal behavior and focus restoration.
- Give disclosures correct expanded state and a controlled region. Show location labels and explain missing or stale source evidence, including partial failures.
- Present source attribution, uncertainty, conflicts, and processing status in text as well as colour.
- Use headings and lists for references; reserve tables for tabular content. Keep long titles, URLs, and changed passages usable on small screens and at high zoom.
- For shadcn forms, preserve generated field-context/ID bindings and show form-wide errors separately; see [the reviewed form examples](../shadcn-ui/references/auth-course-ui.md). Use explicit non-submit button types and suitable input autocomplete attributes.
- Render imported and model-generated text safely.

Verify the relevant add -> saved -> processing -> reference or error -> retry journey by keyboard when the UI exists. Automated jsdom/axe checks supplement actual browser focus, modality and responsive checks.
