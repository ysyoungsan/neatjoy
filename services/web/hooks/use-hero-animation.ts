import { useRef } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { ScrollTrigger } from "gsap/ScrollTrigger";
import { SplitText } from "gsap/SplitText";

import { DESKTOP, MOBILE, SMOOTH_SCROLL } from "./scroll-media";

gsap.registerPlugin(useGSAP, ScrollTrigger, SplitText);

const entrance = {
  autoAlpha: 0,
  yPercent: 100,
  rotation: 7,
  transformOrigin: "left bottom",
  duration: 1,
  stagger: 0.1,
  ease: "power4.out",
};

export function useHeroAnimation() {
  const scene = useRef<HTMLElement>(null);

  useGSAP(() => {
    const root = scene.current;
    if (!root) return;

    const media = gsap.matchMedia();
    media.add("(prefers-reduced-motion: no-preference)", () => {
      // Leave a restored page at its current scroll position on back navigation.
      if (window.scrollY > 0) return;

      const intro = SplitText.create("[data-intro]", {
        type: "lines",
        tag: "span",
        mask: "lines",
        autoSplit: true,
        onSplit: ({ lines }) => gsap.from(lines, entrance),
      });

      gsap.from("[data-title-line]", {
        ...entrance,
        delay: intro.lines.length * entrance.stagger,
      });
      return () => intro.revert();
    }, root);

    media.add({
      desktop: DESKTOP,
      mobile: MOBILE,
      smooth: SMOOTH_SCROLL,
      reduce: "(prefers-reduced-motion: reduce)",
    }, ({ conditions }) => {
      const mobile = conditions?.mobile;
      const reduce = conditions?.reduce;

      if (!mobile) {
        gsap.to("[data-explore]", {
          autoAlpha: 0,
          ease: "none",
          scrollTrigger: { trigger: root, start: "top top", end: "+=60", scrub: true },
        });
      }
      if (reduce) return;

      // The desktop image moves back half the distance travelled by the section.
      gsap.to("[data-hero-photo]", {
        ...(mobile ? { scale: 1.4, opacity: 0.3 } : { yPercent: 50, opacity: 0.5 }),
        ease: "none",
        scrollTrigger: {
          trigger: root,
          start: "top top",
          end: "bottom top",
          scrub: true,
          invalidateOnRefresh: true,
        },
      });

      if (mobile) {
        gsap.to("[data-opening]", {
          autoAlpha: 0,
          yPercent: -6,
          ease: "none",
          scrollTrigger: {
            trigger: root,
            start: "top top",
            end: "top -25%",
            scrub: true,
          },
        });
      }
    }, root);
  }, { scope: scene });

  return scene;
}
