import { useCallback, useRef, type PointerEvent } from "react";
import { useGSAP } from "@gsap/react";
import gsap from "gsap";

import { reveal, sweep } from "./animation-ease";
import { DESKTOP, MOBILE } from "./scroll-media";

gsap.registerPlugin(useGSAP);

const collapsed = "polygon(0% 0%, 100% 0%, 100% 0%, 0% 0%)";
const expanded = "polygon(0% 0%, 100% 0%, 100% 110%, 0% 100%)";
const tilt = 7;
const zoom = 1.3;
const pageAtRest = "translateY(0vh) rotate(0deg) scale(1)";
const pageBehindMenu = `translateY(50vh) rotate(${tilt}deg) scale(${zoom})`;

export function useMenuIconHover() {
  const menuIcon = useRef<HTMLSpanElement>(null);
  const closeIcon = useRef<HTMLSpanElement>(null);
  const rotate = useRef<gsap.QuickToFunc | null>(null);

  // The trigger stays mounted. Give the dialog icon its current angle before paint.
  const attachCloseIcon = useCallback((icon: HTMLSpanElement | null) => {
    closeIcon.current = icon;
    if (icon) icon.style.transform = menuIcon.current?.style.transform ?? "";
  }, []);

  useGSAP(() => {
    const icon = menuIcon.current;
    if (!icon) return;

    gsap.matchMedia().add(`${DESKTOP} and (hover: hover) and (prefers-reduced-motion: no-preference)`, () => {
      rotate.current = gsap.quickTo(icon, "rotation", {
        duration: 0.5,
        ease: sweep,
        onUpdate: () => {
          if (closeIcon.current) closeIcon.current.style.transform = icon.style.transform;
        },
      });
      return () => {
        rotate.current = null;
        if (closeIcon.current) closeIcon.current.style.transform = "";
      };
    });
  });

  const buttonProps = {
    onPointerEnter(event: PointerEvent<HTMLButtonElement>) {
      if (event.pointerType !== "touch") rotate.current?.(90);
    },
    onPointerLeave(event: PointerEvent<HTMLButtonElement>) {
      if (event.pointerType !== "touch") rotate.current?.(0);
    },
  };

  return { menuIcon, attachCloseIcon, buttonProps };
}

export function useMenuPreview() {
  const frame = useRef<HTMLDivElement>(null);
  const activeIndex = useRef(0);
  const requestedIndex = useRef(0);
  const { contextSafe } = useGSAP({ scope: frame });

  const crossfade = contextSafe((images: HTMLImageElement[], next: HTMLImageElement) => {
    const others = images.filter((image) => image !== next);
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const motion = { duration: reduced ? 0 : 1, ease: "circ.out" };

    gsap.killTweensOf(images);
    gsap.set(others, { zIndex: 0 });
    gsap.set(next, { zIndex: 1 });
    // A quick reversal should pick up the photo mid-fade without restarting its zoom.
    if (!reduced && gsap.getProperty(next, "opacity") === 0) {
      gsap.set(next, { scale: zoom, rotation: tilt });
    }
    gsap.to(others, { ...motion, autoAlpha: 0 });
    gsap.to(next, { ...motion, autoAlpha: 1, scale: 1, rotation: 0 });
  });

  async function showPreview(index: number) {
    if (!frame.current?.offsetWidth) return;
    requestedIndex.current = index;
    if (activeIndex.current === index) return;

    const images = Array.from(frame.current.querySelectorAll("img"));
    const next = images[index];
    try {
      await next.decode();
    } catch {
      // Keep the current photo visible if the next one fails to load.
      return;
    }
    if (!frame.current || requestedIndex.current !== index || activeIndex.current === index) return;
    activeIndex.current = index;
    crossfade(images, next);
  }

  return { frame, showPreview };
}

function animatePanel(timeline: gsap.core.Timeline, closing: boolean) {
  const viewport = document.querySelector<HTMLElement>("[data-page-viewport]");
  const page = viewport?.parentElement;
  const motion = { duration: 1, ease: sweep };
  const hidden = { yPercent: -50, scale: zoom, rotation: -tilt, opacity: 0.3 };

  if (page && viewport) {
    // Keep the menu's transforms on the parent, separate from ScrollSmoother's inline styles.
    if (!closing) {
      const center = window.innerHeight / 2 - viewport.getBoundingClientRect().top;
      timeline.set(page, {
        "--menu-page-center": `${center}px`,
        "--menu-page-transform": pageAtRest,
      }, 0);
    }
    timeline.to(page, {
      ...motion,
      "--menu-page-transform": closing ? pageAtRest : pageBehindMenu,
    }, 0);
  }

  if (closing) {
    timeline.to("[data-menu-panel]", { ...motion, clipPath: collapsed }, 0);
    timeline.to("[data-menu-body]", { ...motion, ...hidden }, 0);
  } else {
    timeline.fromTo("[data-menu-panel]", { clipPath: collapsed }, { ...motion, clipPath: expanded }, 0);
    timeline.from("[data-menu-body]", { ...motion, ...hidden }, 0);
    timeline.from("[data-menu-line]", {
      yPercent: 100,
      rotation: tilt,
      transformOrigin: "left bottom",
      opacity: 0,
      stagger: 0.1,
      duration: 1,
      ease: reveal,
    }, 0.5);
  }
}

const bars = "[data-menu-bars] > span";
const cross = "[data-close-icon] > span";

function animateMobileIcon(timeline: gsap.core.Timeline, closing: boolean) {
  // Clip each stroke from one end so the bars and diagonals stay stationary.
  const drawn = { clipPath: "inset(-100% 0% -100% 0%)", opacity: 1 };
  const erased = { clipPath: "inset(-100% 0% -100% 100%)", opacity: 0 };
  const motion = {
    duration: 0.5,
    ease: closing ? (progress: number) => 1 - sweep(1 - progress) : sweep,
  };

  if (!closing) {
    timeline.set(bars, { ...drawn }, 0);
    timeline.set(cross, { ...erased }, 0);
  } else {
    // The menu may have opened at desktop width, with the bars rotated and scaled.
    timeline.set("[data-menu-icon]", { rotation: 0 }, 0);
    timeline.set(bars, { scaleX: 1 }, 0);
  }

  timeline.to(closing ? cross : bars, { ...motion, ...erased, stagger: 0.1 }, 0);
  timeline.to(closing ? bars : cross, { ...motion, ...drawn, stagger: -0.1 }, closing ? 0.4 : 0.5);
}

function animateToggle(timeline: gsap.core.Timeline, closing: boolean) {
  const menu = "[data-menu-label]";
  const close = "[data-close-label]";
  const offset = { yPercent: 25, rotation: tilt, opacity: 0 };

  if (!closing) {
    timeline.set([menu, "[data-menu-icon]"], { opacity: 1 }, 0);
    timeline.set(close, offset, 0);
  }

  timeline.to(closing ? close : menu, {
    yPercent: closing ? 25 : -25,
    rotation: closing ? tilt : -tilt,
    opacity: 0,
    duration: 0.5,
    ease: "power2.in",
  }, 0);
  timeline.to(closing ? menu : close, {
    yPercent: 0, rotation: 0, opacity: 1, duration: 0.5, ease: "power2.out",
  }, 0.5);

  if (window.matchMedia(MOBILE).matches) {
    animateMobileIcon(timeline, closing);
    return;
  }

  if (!closing) timeline.set(cross, { scaleX: 0, opacity: 0 }, 0);
  else timeline.set(bars, { clearProps: "clipPath" }, 0);
  timeline.to("[data-menu-icon]", {
    rotation: closing ? 0 : 90, duration: 0.4, ease: "power2.inOut",
  }, closing ? 0.5 : 0);
  timeline.to(closing ? cross : bars, {
    scaleX: 0, opacity: 0, stagger: 0.1, duration: 0.3, ease: "power2.inOut",
  }, 0);
  timeline.to(closing ? bars : cross, {
    scaleX: 1, opacity: 1, stagger: 0.1, duration: 0.3, ease: "power2.out",
  }, 0.5);
}

export function useMenuAnimation(closing: boolean, onExit: () => void) {
  const panel = useRef<HTMLDivElement>(null);
  const animation = useRef<gsap.core.Timeline | null>(null);

  useGSAP(() => {
    // Stop a partial entrance at its current frame so Escape can interrupt it.
    animation.current?.pause();
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    if (reduced.matches) {
      if (closing) onExit();
      return;
    }

    const timeline = gsap.timeline({ onComplete: closing ? onExit : undefined });
    animation.current = timeline;
    animatePanel(timeline, closing);
    animateToggle(timeline, closing);

    const finish = () => animation.current?.progress(1);
    reduced.addEventListener("change", finish, { once: true });
    return () => reduced.removeEventListener("change", finish);
  }, { scope: panel, dependencies: [closing] });

  return panel;
}
