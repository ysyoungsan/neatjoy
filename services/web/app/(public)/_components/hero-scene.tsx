"use client";

import type { ReactNode } from "react";

import { useHeroAnimation } from "@/hooks/use-hero-animation";
import { cn } from "@/lib/utils";

import styles from "./hero.module.css";

export function HeroScene({ children }: { children: ReactNode }) {
  const scene = useHeroAnimation();

  return (
    <section
      ref={scene}
      aria-labelledby="hero-title"
      className={cn(
        styles.scene,
        "relative isolate grid min-h-[175svh] bg-forest text-on-forest desktop:min-h-[max(136.667vw,150svh)]",
        "**:focus-visible:outline-solid **:focus-visible:outline-2 **:focus-visible:outline-offset-5 **:focus-visible:outline-current",
      )}
    >
      {children}
    </section>
  );
}
