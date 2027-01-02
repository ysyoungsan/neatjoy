import gsap from "gsap";
import { CustomEase } from "gsap/CustomEase";

gsap.registerPlugin(CustomEase);

export const sweep = CustomEase.create("menuSweep", "0.5,0,0,1");
export const reveal = CustomEase.create("menuReveal", "0.04,0.4,0.32,1");
