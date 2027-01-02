import { useRef } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";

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

    // Start the header fade while ScrollSmoother is still easing the Hero into place.
    const updateMode = () => {
      const position = window.scrollY;
      const mode = position < 1 ? "top" : position < window.innerHeight / 2 ? "leaving" : "compact";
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
