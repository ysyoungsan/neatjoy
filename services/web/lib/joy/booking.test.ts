import { expect, test } from "vitest";

import { bookingConfirmation, bookingReceipt, bookingReview } from "./booking";

const confirmation = { booking_revision: 4, review_key: "c".repeat(64) };
const review = {
  ...confirmation,
  property: {
    customer_property_id: "6df3f0e4-2238-4933-b683-70ef91b0f919",
    street_address: "1 Test St", suburb: "Test", region: "NSW", postcode: "2000", country_code: "AU",
  },
  service_name: "Bathroom wash",
  frequency_name: "Once",
  bathroom_count: 1,
  assessment: { booking: {}, bathrooms: [{ answers: { screen: true } }] },
  answer_labels: { screen: "Screen" },
  owner_review_required: true,
};

test("review details stay out of a confirmation and its receipt", () => {
  expect(bookingReview.parse(review)).toEqual(review);
  expect(bookingConfirmation.parse(confirmation)).toEqual(confirmation);
  expect(bookingConfirmation.safeParse(review).success).toBe(false);
  expect(bookingReceipt.safeParse({ ticket_id: "6df3f0e4-2238-4933-b683-70ef91b0f91a" }).success).toBe(true);
});

test.each([
  { booking_revision: "4" }, { review_key: null }, { review_key: "bad" },
  { bathroom_count: 2 }, { preferred_date: "2026-02-31" }, { access_notes: null },
  { configuration: {} }, { owner_review_required: 1 },
])("reject inconsistent or unrecognised review data", (change) => {
  expect(bookingReview.safeParse({ ...review, ...change }).success).toBe(false);
});
