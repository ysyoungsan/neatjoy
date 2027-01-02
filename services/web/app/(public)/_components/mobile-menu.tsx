import { useRef, useState, type MouseEvent } from "react";
import Image from "next/image";
import { Dialog as BaseDialog } from "@base-ui/react/dialog";

import { JoyLauncher } from "@/components/joy/joy-launcher";
import { Dialog, DialogClose, DialogPortal, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { navigation } from "@/content/navigation";
import { useMenuAnimation, useMenuIconHover, useMenuPreview } from "@/hooks/use-menu-animation";
import { cn } from "@/lib/utils";

import styles from "./header.module.css";

const menuItems = [...navigation.links, navigation.account];
const menuToggleClass = cn(
  "flex min-h-11 cursor-pointer items-center gap-[0.85em]",
  "max-desktop:py-header-mobile max-desktop:pr-header-mobile max-desktop:text-header-mobile",
);
const menuIconClass = "grid size-[1.286em] place-items-center desktop:size-[1.125rem]";
const menuLinkClass = cn(
  "relative leading-[1.08333] max-desktop:flex max-desktop:min-h-11 max-desktop:items-center desktop:leading-[1.2]",
  "after:absolute after:inset-x-0 after:-bottom-1 after:h-0.5 after:bg-current",
  "after:origin-right after:scale-x-0 hover:after:origin-left hover:after:scale-x-100",
  "focus-visible:after:origin-left focus-visible:after:scale-x-100",
  "motion-safe:after:transition-transform motion-safe:after:duration-500 motion-safe:after:ease-underline",
);

type MenuPhase = "closed" | "open" | "closing";

type MenuPanelProps = Pick<ReturnType<typeof useMenuIconHover>, "buttonProps" | "attachCloseIcon"> & {
  closing: boolean;
  onExit: () => void;
  closeThen: (action: () => void) => void;
};

function MenuIcon() {
  return (
    <span className="flex aspect-[3/2] w-full flex-col justify-between" aria-hidden="true" data-menu-bars>
      <span className="h-px bg-current" />
      <span className="h-px bg-current" />
      <span className="h-px bg-current" />
    </span>
  );
}

function MenuPanel({ closing, buttonProps, attachCloseIcon, onExit, closeThen }: MenuPanelProps) {
  const panel = useMenuAnimation(closing, onExit);
  const { frame, showPreview } = useMenuPreview();

  function handleLink(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const href = event.currentTarget.href;
    closeThen(() => window.location.assign(href));
  }

  return (
    <BaseDialog.Popup
      ref={panel}
      className={cn(
        "fixed inset-0 z-50 overflow-clip text-on-forest outline-none",
        "**:focus-visible:outline-solid **:focus-visible:outline-2 **:focus-visible:outline-offset-4 **:focus-visible:outline-current",
      )}
    >
      <DialogTitle className="sr-only">{navigation.primary}</DialogTitle>
      <DialogClose
        {...buttonProps}
        aria-label={navigation.close}
        className={cn(
          menuToggleClass,
          "absolute top-0 right-0 z-10 desktop:top-header-top desktop:right-header desktop:text-link",
        )}
      >
        <span className="grid justify-items-end" aria-hidden="true">
          <span data-menu-label className="col-start-1 row-start-1 opacity-0">{navigation.menu}</span>
          <span data-close-label className="col-start-1 row-start-1">{navigation.close}</span>
        </span>
        <span ref={attachCloseIcon} className={menuIconClass} aria-hidden="true">
          <span className="col-start-1 row-start-1 w-full opacity-0" data-menu-icon><MenuIcon /></span>
          <span data-close-icon className="col-start-1 row-start-1 grid w-full">
            <span className="col-start-1 row-start-1 h-px rotate-45 bg-current" />
            <span className="col-start-1 row-start-1 h-px -rotate-45 bg-current" />
          </span>
        </span>
      </DialogClose>

      <div data-menu-panel className="absolute inset-0 overflow-clip bg-forest">
        <div data-menu-body className="h-full overflow-y-auto overscroll-contain">
          <div
            className={cn(
              "grid min-h-full pr-gutter pl-[16.4vw]",
              "max-desktop:items-start max-desktop:pt-menu-top max-desktop:pb-[min(3rem,6svh)]",
              "desktop:grid-cols-[21.333vw_1fr] desktop:items-center desktop:gap-[17vw] desktop:py-24 desktop:pl-[19.8vw]",
            )}
          >
            <div ref={frame} className="relative hidden aspect-[1/1.414] max-h-[60svh] overflow-hidden desktop:block">
              {menuItems.map(({ image }) => (
                <Image
                  key={image}
                  src={image}
                  alt=""
                  fill
                  sizes="21.333vw"
                  className="object-cover opacity-0 first:opacity-100"
                />
              ))}
            </div>
            <nav
              aria-label={navigation.primary}
              className="flex min-w-0 flex-col items-start text-menu tracking-tight desktop:text-menu-desktop desktop:tracking-menu"
            >
              {menuItems.map((item, index) => (
                <div
                  key={item.image}
                  className={cn(
                    "-mb-1 overflow-clip pb-1 focus-within:overflow-visible",
                    !("href" in item) && "max-desktop:mt-[min(7vw,4svh)]",
                  )}
                  onMouseEnter={() => showPreview(index)}
                  onFocus={() => showPreview(index)}
                >
                  <div data-menu-line className="flex">
                    {"href" in item ? (
                      <a href={item.href} onClick={handleLink} className={menuLinkClass}>{item.label}</a>
                    ) : (
                      <JoyLauncher
                        {...item}
                        deferLaunch={closeThen}
                        className={cn(
                          "cursor-pointer text-[1em] tracking-[inherit] [&_svg]:size-[0.7em]!",
                          "max-desktop:text-menu-account max-desktop:tracking-tight",
                          menuLinkClass,
                        )}
                      />
                    )}
                  </div>
                </div>
              ))}
            </nav>
          </div>
        </div>
      </div>
    </BaseDialog.Popup>
  );
}

export function MobileMenu() {
  const [phase, setPhase] = useState<MenuPhase>("closed");
  const { menuIcon, attachCloseIcon, buttonProps } = useMenuIconHover();
  const pendingAction = useRef<(() => void) | null>(null);

  function closeThen(action?: () => void) {
    if (phase !== "open") return;
    pendingAction.current = action ?? null;
    setPhase("closing");
  }

  return (
    <Dialog
      open={phase !== "closed"}
      onOpenChange={(open, event) => {
        if (open) setPhase("open");
        else {
          // Keep the focus trap and scroll lock until the closing animation finishes.
          event.cancel();
          closeThen();
        }
      }}
      onOpenChangeComplete={(open) => {
        if (open) return;
        const action = pendingAction.current;
        pendingAction.current = null;
        // Let the dialog restore focus before a hash link scrolls or Joy takes focus.
        if (action) requestAnimationFrame(action);
      }}
    >
      <DialogTrigger
        {...buttonProps}
        data-closing={phase === "closing" || undefined}
        className={cn(
          styles.menuButton,
          menuToggleClass,
          "pointer-events-auto desktop:absolute desktop:right-header",
        )}
      >
        {navigation.menu}
        <span ref={menuIcon} className={menuIconClass} aria-hidden="true">
          <MenuIcon />
        </span>
      </DialogTrigger>
      <DialogPortal>
        <MenuPanel
          closing={phase !== "open"}
          buttonProps={buttonProps}
          attachCloseIcon={attachCloseIcon}
          onExit={() => setPhase("closed")}
          closeThen={closeThen}
        />
      </DialogPortal>
    </Dialog>
  );
}
