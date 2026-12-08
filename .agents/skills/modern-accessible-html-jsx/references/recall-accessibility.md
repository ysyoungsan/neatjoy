# Recall accessibility patterns

Static review on 2026-10-18 of the user-supplied `build-to-great-recall_without-docs` reference. Paths below are relative to that tree. These are inspected patterns, not a claim that accessibility tests or a browser audit passed.

| Source | Reusable pattern | Confoli consideration |
| --- | --- | --- |
| `components/recall/pdf-dropzone.tsx` | Real file input with label, `useId` guidance/error/status IDs, `aria-describedby`, `aria-invalid`, status and alert text | Keep a picker as an alternative to drag/drop. Apply Confoli's supported inputs and limits, not the reference's one-PDF limits. |
| `components/recall/source-evidence.tsx` | Button with `aria-expanded`/`aria-controls`, linked hidden region, page/passage labels and blockquotes | Preserve source context. Explain partial missing evidence as well as a completely unavailable list. |
| `components/recall/discard-confirmation-dialog.tsx` | Native dialog, labeled title/description, initial cancel focus, Escape/cancel handling and return focus | Use a suitable installed dialog primitive or native dialog for genuinely destructive/unsaved changes. Avoid adding confirmation to ordinary saves. |
| `app/globals.css` | Visible focus and reduced-motion rules | Verify that the rendered controls remain usable with actual content and zoom. |
| `tests/integration/accessibility-review.test.tsx` | jsdom, Testing Library/user-event and axe-core | Useful automated checks; they do not verify native browser modality, focus trapping, screen-reader behavior or layout. |

The reference dialog falls back to toggling the `open` attribute when `showModal` is unavailable. That fallback helps test environments render it, but does not establish modal behavior in a browser. Test the actual dialog implementation, including keyboard dismissal and return focus when the triggering element still exists.

Use appropriate live-region urgency and avoid re-announcing every polling response. Keep loading, saved and failed messages distinct so users understand whether their original is stored. Verify add/save/processing/retry and evidence access with keyboard operation in the real Confoli UI when implemented. No Playwright setup is supplied by this reference.
