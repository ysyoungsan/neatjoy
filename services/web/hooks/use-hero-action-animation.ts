import { useRef } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";

import { sweep } from "./animation-ease";
import { DESKTOP } from "./scroll-media";

gsap.registerPlugin(useGSAP);

const hoverMotion = `${DESKTOP} and (hover: hover) and (prefers-reduced-motion: no-preference)`;

export function useHeroActionAnimation() {
  const button = useRef<HTMLButtonElement>(null);

  useGSAP(() => {
    const element = button.current;
    if (!element) return;

    gsap.matchMedia().add(hoverMotion, () => {
      // Move the contents only, so the button stays under the pointer throughout.
      gsap.set("[data-action-fill]", { scale: 0, opacity: 1 });
      gsap.set("[data-action-arrow]", { xPercent: -100 });
      const timeline = gsap.timeline({ paused: true, defaults: { duration: 0.5, ease: sweep } });
      timeline
        .to("[data-action-fill]", { scale: 1 }, 0)
        .to("[data-action-arrow]", { xPercent: 0, opacity: 1 }, 0)
        .to("[data-action-label]", { x: "0.9em" }, 0)
        .to("[data-action-line]", { scaleX: 0 }, 0);

      const sync = () => {
        if (element.matches(":hover, :focus-visible")) timeline.play();
        else timeline.reverse();
      };
      const events = new AbortController();
      for (const event of ["pointerenter", "pointerleave", "focus", "blur"]) {
        element.addEventListener(event, sync, { signal: events.signal });
      }
      sync();
      return () => events.abort();
    }, element);
  }, { scope: button });

  return button;
}
