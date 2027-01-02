import { images } from "@/content/images";
import type { JoyAction } from "@/content/joy";

export const navigation = {
  brand: "neatjoy",
  monogram: "nj",
  home: "NeatJoy home",
  primary: "Main navigation",
  menu: "Menu",
  close: "Close",
  links: [
    { label: "Services", href: "/#services", image: images.gardenLight },
    { label: "Pricing", href: "/#pricing", image: images.stoneVanity },
  ],
  account: {
    label: "MyCleaning",
    intent: { type: "sign-in" },
    image: images.sunlitTowels,
  } satisfies JoyAction & { image: string },
} as const;
