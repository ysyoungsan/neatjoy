# NeatJoy frontend coding conventions

These conventions apply to the public website, Joy, MyCleaning and the owner dashboard in [`services/web`](../services/web/). Use the [specification](spec.md) for product decisions and the [web package](../services/web/package.json) for dependency versions and scripts. Paths below are relative to `services/web/`.

## Separate code from data

Keep components focused on rendering and interaction. Never hardcode customer-facing copy, configuration, business data or design values in components.

| What changes | Where it belongs |
| --- | --- |
| Headings, button labels, navigation and other static copy | Typed content modules such as `content/hero.ts` and `content/navigation.ts` |
| Deployment settings and service URLs | Configuration or environment variables. Keep secrets on the server. |
| Service options, prices, availability, permissions and booking status | Validated responses from Flask. Keep business rules in the backend. |
| Colours, typography, spacing and radii | Tailwind utilities and semantic theme tokens in [`app/globals.css`](../services/web/app/globals.css) |
| Repeated values with a specific meaning | Named constants near the code that owns them |
| Sample customers, quotes and prices | Test fixtures or mock-ups, never production defaults |

### Example — a Hero button that opens Joy

The following example shows how to structure the Hero when implementing it. The content module and shadcn/ui `Button` are illustrative. The [Joy store](../services/web/lib/joy/joy-store.ts) already exists.

Keep the label and launch intent together in `content/hero.ts`.

```ts
export const hero = {
  title: "Bathroom cleaning. Made effortless.",
  quote: { label: "Get a quote", intent: { type: "quote" } },
} as const;
```

The Hero can render `<h1>{hero.title}</h1>` and `<JoyLauncher {...hero.quote} />`. Only the interactive launcher needs client-side code.

```tsx
"use client";

import { Button } from "@/components/ui/button";
import { useJoyStore, type JoyIntent } from "@/lib/joy/joy-store";

type JoyLauncherProps = { label: string; intent: JoyIntent };

export function JoyLauncher({ label, intent }: JoyLauncherProps) {
  const openJoy = useJoyStore((state) => state.openJoy);

  return (
    <Button type="button" onClick={() => openJoy(intent)}>
      {label}
    </Button>
  );
}
```

Changing the wording only requires a content edit. MyCleaning can reuse the same launcher with a record ID from the selected quote or visit.

## State management

Give each value one owner. Keep state close to the components that use it and derive values that can be calculated from existing state.

| Need | Use | NeatJoy example |
| --- | --- | --- |
| Local UI state | `useState` | A message being typed or a menu being open |
| Direct parent-child communication | Props and callbacks | A selected option and its `onSelect` handler |
| Shared state within a booking flow | React Context with a custom hook such as `useBooking()` | Several steps and a summary sharing unsent selections and validation errors |
| Shared Joy state across the website | Zustand through `useJoyStore` directly, without a provider | Launch intent, selected record ID and active conversation ID |
| Complex transitions | `useReducer` with typed actions | Sending a message, waiting for a reply, handling a failure and retrying |

Use a reducer when transitions become complex. It can run locally or inside a booking provider. Keep network calls outside the reducer.

### Joy store behaviour

- Read only the value or action a client component needs through a selector. Keep the store in memory and out of server-side request handling.
- `openJoy()` opens general chat. `openJoy({ type: "quote" })` starts the quote flow. Sign-in, booking and appointment management also start in Joy.
- Use `useJoyStore(selectIsJoyOpen)` for visibility. A null intent means Joy is closed. Avoid a second visibility flag.
- `closeJoy()` clears the intent and keeps the active conversation ID. Call `resetJoy()` when ending a customer session to clear both.
- Flask owns the saved booking draft, conversation history and confirmed outcomes. Keep credentials, full customer records and duplicate copies of the draft out of Zustand.

## TypeScript and React

- Follow [strict TypeScript](../services/web/tsconfig.json). Use `type` for props, discriminated unions for distinct states and `unknown` for unvalidated input. Avoid `any` and casts that bypass validation.
- Use named function components. Keep pages small, compose sections and extract reusable behaviour into focused hooks. Use compound components such as `Section.Header` when they clarify the structure.
- Default to Server Components. Add `"use client"` at the smallest boundary that needs events, client state or browser APIs.
- Keep route-specific components in the route's `_components/` folder. Share reusable components through `components/`. Use `@/` imports for shared modules and stable record IDs for list keys.

| Item | Convention | Example |
| --- | --- | --- |
| Components and types | PascalCase | `JoyLauncher`, `JoyLauncherProps` |
| Files | kebab-case, preserving Next.js route filenames | `joy-launcher.tsx`, `joy-store.test.ts` |
| Variables, functions and schemas | camelCase | `conversationId`, `sendMessage`, `bookingReview` |
| Hooks and booleans | Descriptive prefixes | `useBooking`, `isOpen`, `hasError`, `canSubmit` |
| Event handlers and callback props | `handle...` and `on...` | `handleSubmit`, `onSubmit` |
| Shared fixed constants | UPPER_SNAKE_CASE | `DEFAULT_PAGE_SIZE` |

## Styling and accessibility

- Prefer shadcn/ui primitives in `components/ui/` when available. Wrap or customise them for reusable NeatJoy behaviour. Compose classes with [`cn()`](../services/web/lib/utils.ts).
- Use Tailwind for layout and responsive styling. Keep complex section animations in scoped CSS or focused hooks. Clean up effects, subscriptions and animations.
- Use semantic HTML, labelled controls, visible keyboard focus and reduced-motion support. Return focus to the launcher when Joy closes.

## Flask and validation

- Route business operations through Flask. Keep REST requests in `lib/api/`, session handling in `lib/auth/` and Joy-specific behaviour in `lib/joy/`. Add SSE handling to `lib/api/` when the backend contract is available.
- Keep shared Zod schemas in `lib/contracts/`. Reuse [existing Joy schemas](../services/web/lib/joy/booking.ts) and derive types with `z.infer`. Match the [API contract](../services/api/README.md) and Pydantic rules for types, bounds, unknown fields, omitted versus null values and errors.
- Validate each response before rendering it. Use [`websiteAction()`](../services/web/lib/joy/website-action.ts) to offer valid controls for the latest reply. Wait for customer confirmation before submitting a booking. Show a confirmed appointment only when Flask confirms it.

## Verification

Run `npm run lint`, `npm run typecheck` and `npm test` from `services/web/`. Use Vitest for state transitions and API contracts. Reset shared stores between tests, as in the [Joy store tests](../services/web/lib/joy/joy-store.test.ts).

Use Playwright for customer and owner journeys. Check desktop and mobile layouts, keyboard navigation, loading, errors and retries. Use fixtures, mocks or provider sandboxes for routine checks.
