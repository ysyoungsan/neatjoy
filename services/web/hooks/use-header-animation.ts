import { useRef } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";

import { MOBILE } from "./scroll-media";

gsap.registerPlugin(useGSAP);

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

    const mobile = window.matchMedia(MOBILE);
    let previousPosition = window.scrollY;
    let scrollingUp = false;

    const updateMode = () => {
      const position = window.scrollY;
      // A resize at the same scroll position should preserve the last direction.
      if (position !== previousPosition) {
        scrollingUp = position < previousPosition;
        previousPosition = position;
      }

      const showMonogram = position >= window.innerHeight / 2 && (!mobile.matches || scrollingUp);
      const mode = position < 1 ? "top" : showMonogram ? "compact" : "leaving";
      if (element.dataset.mode !== mode) element.dataset.mode = mode;
    };

    updateMode();
    window.addEventListener("scroll", updateMode, { passive: true });
    window.addEventListener("resize", updateMode);
    return () => {
      window.removeEventListener("scroll", updateMode);
      window.removeEventListener("resize", updateMode);
    };
  }, { scope: header });

  return header;
}
