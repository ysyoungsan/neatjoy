import { ArrowDown } from "lucide-react";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { hero } from "@/content/hero";

import { HeroBackground } from "./hero-background";
import { HeroScene } from "./hero-scene";
import styles from "./hero.module.css";

export function Hero() {
  return (
    <HeroScene>
      <HeroBackground />
      <div className={styles.content}>
        <div className={styles.opening} data-opening>
          <p className={styles.intro} data-intro>{hero.introduction}</p>
          <h1 id="hero-title" className={styles.headline} aria-label={hero.headline.join(" ")}>
            {hero.headline.map((line) => (
              <span className={styles.mask} key={line} aria-hidden="true">
                <span className="block" data-title-line>{line}</span>
              </span>
            ))}
          </h1>
          <a className={styles.explore} href="#hero-details" data-explore>
            <span className={styles.exploreLabel}>{hero.explore}</span>
            <ArrowDown aria-hidden="true" strokeWidth={1.5} />
          </a>
        </div>
        <div id="hero-details" className={styles.details}>
          {hero.details.map(({ id, text, action }) => (
            <div key={id} id={id} className={styles.detail}>
              <p>{text}</p>
              <JoyLauncher {...action} className={styles.action} />
            </div>
          ))}
        </div>
      </div>
    </HeroScene>
  );
}
