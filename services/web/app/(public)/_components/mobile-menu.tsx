import { useState } from "react";
import { X } from "lucide-react";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { Dialog, DialogClose, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { navigation } from "@/content/navigation";

import styles from "./header.module.css";

export function MobileMenu() {
  const [isOpen, setIsOpen] = useState(false);
  const close = () => setIsOpen(false);

  return (
    <Dialog open={isOpen} onOpenChange={setIsOpen}>
      <DialogTrigger className={styles.menuButton}>
        {navigation.menu}
        <span className={styles.bars} aria-hidden="true" />
      </DialogTrigger>
      <DialogContent className={styles.panel} showCloseButton={false}>
        <div className="flex items-center justify-between">
          <DialogTitle className={styles.brand}>{navigation.brand}</DialogTitle>
          <DialogClose className="flex min-h-11 items-center gap-2">
            {navigation.close}
            <X className="size-5" strokeWidth={1.5} aria-hidden="true" />
          </DialogClose>
        </div>
        <nav aria-label={navigation.primary} className={styles.menuLinks}>
          {navigation.links.map(({ label, href }) => (
            <a key={href} href={href} onClick={close}>{label}</a>
          ))}
          <JoyLauncher {...navigation.account} onLaunch={close} />
        </nav>
      </DialogContent>
    </Dialog>
  );
}
