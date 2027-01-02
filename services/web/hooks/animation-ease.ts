import gsap from "gsap";
import { CustomEase } from "gsap/CustomEase";

gsap.registerPlugin(CustomEase);

export const sweep = CustomEase.create("menuSweep", "0.5,0,0,1");
