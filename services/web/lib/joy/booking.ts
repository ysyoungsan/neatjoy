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
