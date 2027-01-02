import Image from "next/image";

import { hero } from "@/content/hero";
import { cn } from "@/lib/utils";

import styles from "./hero.module.css";

export function HeroBackground() {
  return (
    <div
      aria-hidden="true"
      className={cn(
        styles.background,
        "pointer-events-none inset-0 overflow-hidden desktop:absolute",
        "max-desktop:sticky max-desktop:col-start-1 max-desktop:row-start-1 max-desktop:h-svh max-desktop:self-start",
      )}
    >
      {/* Offset the frame independently of the scroll transform on the photo. */}
      <div className="absolute inset-0 desktop:motion-safe:translate-y-[max(-25%,50svh-50%)]">
        <Image
          src={hero.image}
          alt=""
          fill
          preload
          sizes="(max-width: 640px) 75vh, 100vw"
          className="object-cover object-[59%_center] motion-safe:will-change-transform desktop:motion-safe:object-[59%_top]"
          data-hero-photo
        />
      </div>
    </div>
  );
}
