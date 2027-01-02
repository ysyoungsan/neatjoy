import type { JoyAction } from "@/content/joy";

export const hero = {
  image: "/images/hero.jpg", // Garden light by Alexander Mass, unsplash.com/photos/Tw_sCzSKi0s
  introduction:
    "We clean bathrooms for busy households across north‑west Sydney, so your weekends are yours again.",
  headline: ["Clean", "feels", "different."],
  explore: "Scroll to explore",
  details: [
    {
      id: "services",
      text: "From the glass in your shower to the taps on your basin, we take care of the details that make your bathroom feel fresh.",
      action: { label: "Talk to Joy", intent: { type: "chat" } },
    },
    {
      id: "pricing",
      text: "Your quote depends on the size, features and condition of each bathroom.",
      action: { label: "Get a quote", intent: { type: "quote" } },
    },
  ],
} as const satisfies {
  image: string;
  introduction: string;
  headline: readonly string[];
  explore: string;
  details: readonly { id: string; text: string; action: JoyAction }[];
};
