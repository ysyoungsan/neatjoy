import { z } from "zod";

const version = { schema_version: z.literal(1) };
const ticket = { ...version, ticket_id: z.uuid() };

// The event name comes from the SSE event line. Only the data line contains JSON.
export const ticketEvent = z.discriminatedUnion("event", [
  z.strictObject({
    event: z.literal("sync"),
    data: z.strictObject(version),
  }),
  z.strictObject({
    event: z.literal("ticket_status_changed"),
    data: z.strictObject(ticket),
  }),
  z.strictObject({
    event: z.literal("approval_request"),
    data: z.strictObject({ ...ticket, approval_id: z.uuid() }),
  }),
  z.strictObject({
    event: z.literal("input_request"),
    data: z.strictObject({ ...ticket, input_request_id: z.uuid() }),
  }),
]);

export type TicketEvent = z.infer<typeof ticketEvent>;
