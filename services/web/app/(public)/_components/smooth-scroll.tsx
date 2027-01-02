"use client";

import { useRef, type ReactNode } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";
import { ScrollSmoother } from "gsap/ScrollSmoother";
import { ScrollTrigger } from "gsap/ScrollTrigger";

import { SMOOTH_SCROLL } from "@/hooks/scroll-media";

gsap.registerPlugin(useGSAP, ScrollTrigger, ScrollSmoother);

// One wheel step covers about half the distance in 100ms, then eases to rest.
const SCROLL_SETTLE_SECONDS = 1.1;

export function SmoothScroll({ children }: { children: ReactNode }) {
  const wrapper = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);

  useGSAP(() => {
    gsap.matchMedia().add(SMOOTH_SCROLL, () => {
      const viewport = wrapper.current;
      if (!viewport || !content.current) return;

      const initialScroll = window.scrollY;
      const smoother = ScrollSmoother.create({
        wrapper: viewport,
        content: content.current,
        smooth: SCROLL_SETTLE_SECONDS,
        // Focus inside a portalled dialog should never move the page behind it.
        onFocusIn: (_, event) => event.target instanceof Node && viewport.contains(event.target),
        // ScrollTrigger handles viewport changes. A second resize refresh replays restored scroll.
        autoResize: false,
      });
      // Preserve the current view after a resize or a change to reduced motion.
      if (initialScroll > 0) smoother.scrollTop(initialScroll);

      // Hash links can scroll the fixed wrapper. Keep one scroll position for ScrollTrigger.
      const handleAnchorScroll = () => {
        if (!viewport.scrollTop) return;
        const target = smoother.scrollTop() + viewport.scrollTop;
        viewport.scrollTop = 0;
        smoother.scrollTo(target, true);
      };

      viewport.addEventListener("scroll", handleAnchorScroll);
      return () => viewport.removeEventListener("scroll", handleAnchorScroll);
    });
  }, { scope: wrapper });

  return (
    <div ref={wrapper} data-page-viewport>
      <div ref={content}>{children}</div>
    </div>
  );
}
