"use client";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { navigation } from "@/content/navigation";
import { useHeaderAnimation } from "@/hooks/use-header-animation";

import { MobileMenu } from "./mobile-menu";
import styles from "./header.module.css";

export function Header() {
  const header = useHeaderAnimation();

  return (
    <header ref={header} className={styles.header}>
      <a className={styles.brand} aria-label={navigation.home} href="#top">
        <span className={styles.wordmark}>{navigation.brand}</span>
        <span className={styles.monogram}>{navigation.monogram}</span>
      </a>
      <nav aria-label={navigation.primary} className={styles.links}>
        {navigation.links.map(({ label, href }) => (
          <a className={styles.link} href={href} key={href}>{label}</a>
        ))}
        <JoyLauncher {...navigation.account} className={styles.link} />
      </nav>
      <MobileMenu />
    </header>
  );
}
