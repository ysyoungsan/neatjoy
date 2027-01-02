import { ArrowDown } from "lucide-react";

import { hero } from "@/content/hero";
import { cn } from "@/lib/utils";

import { HeroAction } from "./hero-action";
import { HeroBackground } from "./hero-background";
import { HeroScene } from "./hero-scene";
import styles from "./hero.module.css";

export function Hero() {
  return (
    <HeroScene>
      <HeroBackground />
      <div className="relative col-start-1 row-start-1 mx-gutter pb-[max(9vw,6rem)] text-hero-copy">
        <div
          data-opening
          className={cn(
            "max-desktop:flex max-desktop:min-h-svh max-desktop:flex-col max-desktop:items-start",
            "max-desktop:justify-end max-desktop:pt-32 max-desktop:pb-[10.5vw]",
            "desktop:pt-[clamp(9rem,100svh-31vw,30.56vw)] desktop:portrait:pt-[calc(100svh-66vw)]",
          )}
        >
          <p className="max-w-[max(19em,36.8vw)] text-balance text-shadow-hero" data-intro>
            {hero.introduction}
          </p>
          <h1
            id="hero-title"
            aria-label={hero.headline.join(" ")}
            className={cn(
              "my-[6.667vw] -ml-[0.055em] flex scroll-mt-[8vh] flex-col",
              "text-[17vw] leading-[0.92] font-[370] tracking-hero",
              "desktop:mt-[min(8.055vw,13svh)] desktop:mb-0 desktop:text-hero-display",
            )}
          >
            {hero.headline.map((line) => (
              <span className={styles.mask} key={line} aria-hidden="true">
                <span className="block" data-title-line>
                  <span className="block" data-title-exit>{line}</span>
                </span>
              </span>
            ))}
          </h1>
          <p
            data-explore
            className={cn(
              "flex cursor-default items-center gap-[0.75em] text-link tracking-[-0.02em] text-shadow-explore",
              "max-desktop:min-w-11 desktop:absolute desktop:top-[calc(100svh-var(--spacing-header)-2.25rem)] desktop:min-h-11",
              "desktop:right-[calc(var(--spacing-header)-var(--spacing-gutter))]",
            )}
          >
            <span className="sr-only desktop:not-sr-only">{hero.explore}</span>
            <ArrowDown aria-hidden="true" strokeWidth={1.5} className="size-[1.2em]" />
          </p>
        </div>
        <div
          id="hero-details"
          className={cn(
            "flex flex-col gap-12 pb-4 max-desktop:mb-[7svh]",
            "desktop:mt-[max(4rem,7.5vw)] desktop:grid desktop:grid-cols-12 desktop:gap-[2.22vw] desktop:py-0",
          )}
        >
          {hero.details.map(({ id, text, action }) => (
            <div
              key={id}
              id={id}
              className={cn(
                "group/detail flex scroll-mt-header flex-col items-start gap-5 text-pretty text-shadow-hero",
                "desktop:col-span-5 desktop:gap-[max(1.5rem,5.3vw)] desktop:last:col-[9/-1]",
              )}
            >
              <p>{text}</p>
              <HeroAction {...action} />
            </div>
          ))}
        </div>
      </div>
    </HeroScene>
  );
}
