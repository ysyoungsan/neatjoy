import { expect, test } from "vitest";

import {
  bookingConfirmation, bookingReceipt, bookingReview, pendingOwnerReviews, pendingQuotes, quoteHistory, ticketStatus,
} from "./booking";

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

const approval = {
  ticket_id: "6df3f0e4-2238-4933-b683-70ef91b0f91a",
  approval_id: "c93859d4-c793-4633-93f0-5e6b8b52c707",
  requested_at: "2026-12-21T13:14:00Z",
  approval_expires_at: null,
  property: review.property,
};

const offer = {
  quote_id: "7df3f0e4-2238-4933-b683-70ef91b0f911",
  revision: 2, total_minor: 10400, currency: "AUD", expires_at: "2026-12-26T10:00:00+11:00",
  scope: { inclusions: ["Shower"] }, terms: { payment: "after_service" },
};

test("a pending quote identifies the exact offer, amount and approval", () => {
  const quote = { ...approval, ...offer };
  const page = { quotes: [quote], next_offset: 1 };
  expect(pendingQuotes.parse(page)).toEqual(page);
  for (const change of [
    { approval_id: null }, { revision: 0 }, { total_minor: "10400" }, { currency: "aud" },
    { terms: [] }, { expires_at: "yesterday" }, { request_json: {} },
  ]) {
    expect(pendingQuotes.safeParse({ ...page, quotes: [{ ...quote, ...change }] }).success).toBe(false);
  }
});

test("only closed tickets carry a closure reason", () => {
  const ticket = {
    ticket_id: approval.ticket_id, property: review.property, submitted_at: approval.requested_at,
    updated_at: approval.requested_at, closure_reason: null,
  };
  for (const status of ["submitted", "open", "in_progress"]) {
    expect(ticketStatus.safeParse({ ...ticket, status }).success).toBe(true);
    expect(ticketStatus.safeParse({ ...ticket, status, closure_reason: "declined" }).success).toBe(false);
  }
  expect(ticketStatus.safeParse({ ...ticket, status: "closed" }).success).toBe(false);
  expect(ticketStatus.safeParse({ ...ticket, status: "closed", closure_reason: "completed" }).success).toBe(true);
  expect(ticketStatus.safeParse({ ...ticket, status: "open", execution_block: {} }).success).toBe(false);
});

test("history separates the customer decision from the Worker's quote status", () => {
  const item = {
    ...offer, ticket_id: approval.ticket_id, property: review.property, created_at: approval.requested_at,
    decision: "approved", decided_at: approval.requested_at, status: "accepted",
  };
  const page = { quotes: [item, { ...item, status: "declined", decision: "declined" },
    { ...item, status: "offered" }], next_offset: null };
  expect(quoteHistory.parse(page)).toEqual(page);
  for (const change of [{ status: "draft" }, { decision: null }, { decided_at: null }, { request_json: {} }]) {
    expect(quoteHistory.safeParse({ ...page, quotes: [{ ...item, ...change }] }).success).toBe(false);
  }
});

test("owner reviews carry assessment answers or legacy flags without internal rules", () => {
  const booking = { ...approval, service: "wash", frequency: "monthly", bathroom_count: 1 };
  for (const details of [{ assessment: review.assessment }, { condition_flags: ["unsure"] }]) {
    const page = { reviews: [{ ...booking, ...details }], next_offset: null };
    expect(pendingOwnerReviews.parse(page)).toEqual(page);
  }
  for (const change of [{ configuration: {} }, { condition_flags: [] }, { bathroom_count: 2 }]) {
    const item = { ...booking, assessment: review.assessment, ...change };
    expect(pendingOwnerReviews.safeParse({ reviews: [item], next_offset: null }).success).toBe(false);
  }
});
