import Image from "next/image";

import { hero } from "@/content/hero";

import styles from "./hero.module.css";

export function HeroBackground() {
  return (
    <div aria-hidden="true" className={styles.background}>
      <div className={styles.frame}>
        <Image
          src={hero.image}
          alt=""
          fill
          preload
          sizes="(max-width: 640px) 75vh, 100vw"
          className={styles.photo}
          data-hero-photo
        />
      </div>
    </div>
  );
}
