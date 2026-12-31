import { z } from "zod";

const key = z.string().regex(/^[A-Za-z_][A-Za-z0-9_]*$/);
const scalar = z.union([z.boolean(), z.number(), z.string()]);
const answers = z.record(key, z.union([scalar, z.array(scalar)]));

export const bookingConfirmation = z.strictObject({
  booking_revision: z.int().nonnegative(),
  review_key: z.string().regex(/^[a-f0-9]{64}$/),
});

export const bookingReview = z.strictObject({
  ...bookingConfirmation.shape,
  property: z.strictObject({
    customer_property_id: z.uuid(),
    street_address: z.string(),
    suburb: z.string(),
    region: z.string(),
    postcode: z.string(),
    country_code: z.string(),
  }),
  service_name: z.string(),
  frequency_name: z.string(),
  bathroom_count: z.int().positive(),
  assessment: z.strictObject({
    booking: answers,
    bathrooms: z.array(z.strictObject({
      label: z.string().regex(/\S/).optional(),
      answers,
    })),
  }),
  answer_labels: z.record(key, z.string()),
  preferred_date: z.iso.date().optional(),
  preferred_time: z.enum(["morning", "afternoon"]).optional(),
  access_notes: z.string().regex(/\S/).max(500).optional(),
  owner_review_required: z.boolean(),
}).refine((review) => review.bathroom_count === review.assessment.bathrooms.length);

export const bookingReceipt = z.strictObject({ ticket_id: z.uuid() });

const timestamp = z.iso.datetime({ offset: true });
const pendingApproval = {
  ...bookingReceipt.shape,
  approval_id: z.uuid(),
  requested_at: timestamp,
  approval_expires_at: timestamp.nullable(),
  property: bookingReview.shape.property,
};
const nextOffset = z.int().nonnegative().nullable();
const details = z.record(z.string(), z.json());

export const pendingQuotes = z.strictObject({
  quotes: z.array(z.strictObject({
    ...pendingApproval,
    quote_id: z.uuid(),
    revision: z.int().positive(),
    scope: details,
    terms: details,
    total_minor: z.int().min(0).max(2_147_483_647),
    currency: z.string().regex(/^[A-Z]{3}$/),
    expires_at: timestamp.nullable(),
  })),
  next_offset: nextOffset,
});

const ownerReview = z.strictObject({
  ...pendingApproval,
  service: key,
  frequency: key,
  bathroom_count: bookingReview.shape.bathroom_count,
  assessment: bookingReview.shape.assessment.optional(),
  condition_flags: z.array(key).optional(),
  preferred_date: bookingReview.shape.preferred_date,
  preferred_time: bookingReview.shape.preferred_time,
  access_notes: bookingReview.shape.access_notes,
}).refine((item) => item.assessment
  ? item.condition_flags === undefined && item.bathroom_count === item.assessment.bathrooms.length
  : item.condition_flags !== undefined);

export const pendingOwnerReviews = z.strictObject({
  reviews: z.array(ownerReview),
  next_offset: nextOffset,
});
