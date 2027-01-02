import type { JoyAction } from "@/content/joy";

export const navigation = {
  brand: "neatjoy",
  monogram: "nj",
  home: "NeatJoy home",
  primary: "Main navigation",
  menu: "Menu",
  close: "Close",
  links: [
    { label: "Services", href: "/#services" },
    { label: "Pricing", href: "/#pricing" },
  ],
  account: { label: "MyCleaning", intent: { type: "sign-in" } } satisfies JoyAction,
} as const;
