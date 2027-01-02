"use client";

import type { ReactNode } from "react";

import { useHeroAnimation } from "@/hooks/use-hero-animation";

import styles from "./hero.module.css";

export function HeroScene({ children }: { children: ReactNode }) {
  const scene = useHeroAnimation();

  return (
    <section ref={scene} aria-labelledby="hero-title" className={styles.scene}>
      {children}
    </section>
  );
}
