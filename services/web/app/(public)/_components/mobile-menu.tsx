import { useState } from "react";
import { X } from "lucide-react";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { Dialog, DialogClose, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { navigation } from "@/content/navigation";
import { cn } from "@/lib/utils";

import styles from "./header.module.css";

export function MobileMenu() {
  const [isOpen, setIsOpen] = useState(false);
  const close = () => setIsOpen(false);

  return (
    <Dialog open={isOpen} onOpenChange={setIsOpen}>
      <DialogTrigger
        className={cn(
          styles.menuButton,
          "pointer-events-auto flex min-h-11 cursor-pointer items-center gap-[0.85em]",
          "desktop:absolute desktop:right-header",
        )}
      >
        {navigation.menu}
        <span className="h-2 w-5 border-y border-current" aria-hidden="true" />
      </DialogTrigger>
      <DialogContent
        showCloseButton={false}
        className={cn(
          "h-dvh max-w-none grid-rows-[auto_1fr] overflow-y-auto rounded-none sm:max-w-none",
          "bg-forest px-header pt-header-top pb-[8vh] text-on-forest",
          "**:focus-visible:outline-solid **:focus-visible:outline-2 **:focus-visible:outline-offset-4 **:focus-visible:outline-current",
        )}
      >
        <div className="flex items-center justify-between">
          <DialogTitle className="inline-grid min-h-11 items-center">
            <span className="text-brand">{navigation.brand}</span>
          </DialogTitle>
          <DialogClose className="flex min-h-11 items-center gap-2">
            {navigation.close}
            <X className="size-5" strokeWidth={1.5} aria-hidden="true" />
          </DialogClose>
        </div>
        <nav
          aria-label={navigation.primary}
          className={cn(
            "flex flex-col items-start justify-center gap-[0.2em] text-menu *:hover:text-lime-leaf",
            "pl-[max(0px,var(--spacing-gutter)-var(--spacing-header))]",
          )}
        >
          {navigation.links.map(({ label, href }) => (
            <a key={href} href={href} onClick={close}>{label}</a>
          ))}
          <JoyLauncher
            {...navigation.account}
            onLaunch={close}
            className="cursor-pointer text-[1em] leading-[inherit] tracking-[inherit] [&_svg]:size-[0.7em]!"
          />
        </nav>
      </DialogContent>
    </Dialog>
  );
}
