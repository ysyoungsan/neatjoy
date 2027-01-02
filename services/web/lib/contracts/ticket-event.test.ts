import { expect, test } from "vitest";

import { ticketEvent } from "./ticket-event";

const version = { schema_version: 1 };
const ticket = { ...version, ticket_id: "a984bbd9-583b-434f-9711-a882aa38ab13" };
const id = "a3e5062c-75fc-4ffc-a788-a0028e9c2a3b";

test.each([
  { event: "sync", data: version },
  { event: "ticket_status_changed", data: ticket },
  { event: "approval_request", data: { ...ticket, approval_id: id } },
  { event: "input_request", data: { ...ticket, input_request_id: id } },
])("accepts the Flask $event contract", (value) => {
  expect(ticketEvent.parse(value)).toEqual(value);
});

test.each([
  { event: "approval_decided", data: { ...ticket, approval_id: id } },
  { event: "heartbeat", data: version },
  { event: "sync", data: ticket },
  { event: "sync", data: { schema_version: "1" } },
  { event: "sync", data: { schema_version: 2 } },
  { event: "ticket_status_changed", data: { ...ticket, status: "closed" } },
  { event: "ticket_status_changed", data: { ...version, ticket_id: "invalid" } },
  { event: "approval_request", data: ticket },
  { event: "input_request", data: { ...ticket, approval_id: id } },
  { event: "input_request", data: { ...ticket, input_request_id: null } },
])("rejects invalid $event data", (value) => {
  expect(ticketEvent.safeParse(value).success).toBe(false);
});
