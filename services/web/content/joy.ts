import type { JoyIntent } from "@/lib/joy/joy-store";

export type JoyAction = { label: string; intent: JoyIntent };

export const joyEntry = {
  name: "Joy",
  chat: {
    title: "Talk to Joy",
    description: "Chat is coming soon. You’ll be able to ask about a clean, request a quote or manage a visit here.",
  },
  quote: {
    title: "Get a quote",
    description: "Online quotes are coming soon. Joy will ask about your bathrooms and postcode before you book.",
  },
  "sign-in": {
    title: "MyCleaning",
    description: "Sign-in is coming soon. You’ll use Joy to access your quotes and manage your visits.",
  },
};
