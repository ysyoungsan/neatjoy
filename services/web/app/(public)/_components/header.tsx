"use client";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { navigation } from "@/content/navigation";
import { useHeaderAnimation } from "@/hooks/use-header-animation";
import { cn } from "@/lib/utils";

import { MobileMenu } from "./mobile-menu";
import styles from "./header.module.css";

const linkClassName = cn(
  styles.link,
  "relative inline-flex min-h-11 cursor-pointer items-center gap-[0.15em]",
  "text-[1em] leading-[inherit] tracking-tight",
);

export function Header() {
  const header = useHeaderAnimation();

  return (
    <header
      ref={header}
      className={cn(
        styles.header,
        "pointer-events-none fixed inset-x-0 top-0 z-10 flex justify-between",
        "max-desktop:items-start max-desktop:pl-header-mobile",
        "desktop:items-center desktop:px-header desktop:pt-header-top",
        "text-(length:--text-link) text-on-forest text-shadow-header",
        "**:focus-visible:outline-solid **:focus-visible:outline-2 **:focus-visible:outline-offset-4 **:focus-visible:outline-current",
      )}
    >
      <a
        className={cn(
          styles.brand,
          "pointer-events-auto inline-grid min-h-11 text-brand desktop:items-center",
          "max-desktop:mt-[6.5vw] max-desktop:min-w-11 max-desktop:items-start max-desktop:text-brand-mobile",
        )}
        aria-label={navigation.home}
        href="#top"
      >
        <span className={cn(styles.wordmark, "col-start-1 row-start-1")}>{navigation.brand}</span>
        <span className={cn(styles.monogram, "col-start-1 row-start-1 w-max text-[1.5em] desktop:text-[1.25em]")}>
          {navigation.monogram}
        </span>
      </a>
      <nav
        aria-label={navigation.primary}
        className={cn(styles.links, "pointer-events-auto hidden items-center gap-[max(1.75rem,2.2vw)] desktop:flex")}
      >
        {navigation.links.map(({ label, href }) => (
          <a className={linkClassName} href={href} key={href}>{label}</a>
        ))}
        <JoyLauncher {...navigation.account} className={linkClassName} />
      </nav>
      <MobileMenu />
    </header>
  );
}
