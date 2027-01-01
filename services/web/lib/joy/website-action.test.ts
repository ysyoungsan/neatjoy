import { expect, test } from "vitest";

import { websiteAction } from "./website-action";

const blocks = [{ type: "text", text: "Choose your property." }];
const guest = { isOpen: true, isLatest: true, visitor: "guest" } as const;
const customer = {
  ...guest, visitor: "customer", bookingRevision: 2, hasProperties: true,
} as const;
const selection = { blocks, action: "select_property", booking_revision: 2 };

test("a sign-in invitation expires when the guest signs in", () => {
  const reply = { blocks, action: "request_sign_in" };
  expect(websiteAction(reply, guest)).toEqual({ action: "request_sign_in" });
  expect(websiteAction(reply, customer)).toBeNull();
  expect(websiteAction({ blocks, action: "none" }, guest)).toBeNull();
});

test.each(["select_property", "register_property", "review_booking"])(
  "only the latest reply to a signed-in customer can offer %s",
  (action) => {
    const reply = { ...selection, action };
    expect(websiteAction(reply, customer)).toEqual({ action, booking_revision: 2 });
    expect(websiteAction(reply, guest)).toBeNull();
    expect(websiteAction(reply, { ...customer, bookingRevision: 3 })).toBeNull();
    expect(websiteAction(reply, { ...customer, isOpen: false })).toBeNull();
    expect(websiteAction(reply, { ...customer, isLatest: false })).toBeNull();
  },
);

test("a new customer can register a first property before reviewing", () => {
  const state = { ...customer, bookingRevision: 0, hasProperties: false };
  const reply = { ...selection, booking_revision: 0 };
  expect(websiteAction(reply, state)).toEqual({ action: "register_property", booking_revision: 0 });
  expect(websiteAction({ ...reply, action: "review_booking" }, state)).toBeNull();
});

test.each([
  { blocks, action: "review_booking" },
  { ...selection, booking_revision: "2" },
  { ...selection, booking_revision: null },
  { ...selection, action: "confirm_booking" },
  { ...selection, customer_property_id: "untrusted" },
  { ...selection, url: "untrusted" },
  { ...selection, blocks: [] },
])("malformed or unrecognised content has no action", (content) => {
  expect(websiteAction(content, customer)).toBeNull();
});
