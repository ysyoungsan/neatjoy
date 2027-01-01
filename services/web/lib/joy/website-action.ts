import { z } from "zod";

const blocks = z.array(z.strictObject({
  type: z.literal("text"),
  text: z.string().regex(/\S/).regex(/^[^\x00]+$/),
})).min(1);

const assistantContent = z.discriminatedUnion("action", [
  z.strictObject({ blocks, action: z.enum(["none", "request_sign_in"]) }),
  z.strictObject({
    blocks,
    action: z.enum(["select_property", "register_property", "review_booking"]),
    booking_revision: z.int().nonnegative(),
  }),
]);

type ConversationState = {
  isOpen: boolean;
  isLatest: boolean;
} & (
  | { visitor: "guest" }
  | { visitor: "customer"; bookingRevision: number; hasProperties: boolean }
);

// Resolve a control for the current assistant message. Never run an operation on receipt.
export function websiteAction(content: unknown, state: ConversationState) {
  if (!state.isOpen || !state.isLatest) return null;

  const result = assistantContent.safeParse(content);
  if (!result.success) return null;
  const reply = result.data;
  if (!("booking_revision" in reply)) {
    return state.visitor === "guest" && reply.action === "request_sign_in"
      ? { action: reply.action }
      : null;
  }

  if (state.visitor !== "customer" || reply.booking_revision !== state.bookingRevision) {
    return null;
  }
  if (reply.action === "review_booking" && !state.hasProperties) return null;

  const action = reply.action === "select_property" && !state.hasProperties
    ? "register_property"
    : reply.action;
  return { action, booking_revision: reply.booking_revision };
}
