import { useRef } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";

gsap.registerPlugin(useGSAP, ScrollTrigger);

export function useHeaderAnimation() {
  const header = useRef<HTMLElement>(null);

  useGSAP(() => {
    const element = header.current;
    if (!element) return;

    gsap.matchMedia().add("(prefers-reduced-motion: no-preference)", () => {
      if (window.scrollY > 0) return;
      gsap.from("nav > *", {
        opacity: 0,
        yPercent: 50,
        rotation: 7,
        stagger: 0.1,
        duration: 1,
        ease: "power4.out",
        clearProps: "opacity,transform",
      });
    }, element);

    const update = ({ progress }: ScrollTrigger) => {
      const mode = progress === 0 ? "top" : progress < 1 ? "leaving" : "compact";
      if (element.dataset.mode !== mode) element.dataset.mode = mode;
    };

    ScrollTrigger.create({
      start: 0,
      end: () => window.innerHeight / 2,
      onUpdate: update,
      onRefresh: update,
    });
  }, { scope: header });

  return header;
}
