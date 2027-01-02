"use client";

import { ArrowRight } from "lucide-react";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import type { JoyAction } from "@/content/joy";
import { useHeroActionAnimation } from "@/hooks/use-hero-action-animation";
import { cn } from "@/lib/utils";

export function HeroAction(action: JoyAction) {
  const button = useHeroActionAnimation();

  return (
    <JoyLauncher
      {...action}
      ref={button}
      className={cn(
        "relative mt-auto min-h-11 cursor-pointer text-base leading-tight tracking-[-0.02em]",
        "-ml-[1.125em] pl-[1.125em] desktop:-ml-[2em] desktop:pr-[0.9em] desktop:pl-[2em]",
        "desktop:text-hero-action group-target/detail:text-lime-leaf",
      )}
    >
      <span
        aria-hidden="true"
        className="absolute left-0 grid size-[1.125em] place-items-center overflow-hidden rounded-full desktop:size-[2.4375em]"
      >
        <span className="size-[0.375em] rounded-full border border-current" />
        <span data-action-fill className="absolute inset-0 rounded-full bg-on-forest opacity-0" />
        <span data-action-arrow className="absolute inset-0 grid place-items-center text-forest opacity-0">
          <ArrowRight className="size-[0.95em]" strokeWidth={2.25} />
        </span>
      </span>
      <span data-action-label className="relative">
        {action.label}
        <span data-action-line className="absolute inset-x-0 -bottom-px h-px origin-right bg-current" />
      </span>
    </JoyLauncher>
  );
}
