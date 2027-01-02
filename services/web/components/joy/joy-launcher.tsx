"use client";

import type { ReactNode, Ref } from "react";
import { ArrowUpRight } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { JoyAction } from "@/content/joy";
import { useJoyStore } from "@/lib/joy/joy-store";
import { cn } from "@/lib/utils";

type JoyLauncherProps = JoyAction & {
  ref?: Ref<HTMLButtonElement>;
  children?: ReactNode;
  className?: string;
  deferLaunch?: (launch: () => void) => void;
};

export function JoyLauncher({ ref, label, intent, children, className, deferLaunch }: JoyLauncherProps) {
  const openJoy = useJoyStore((state) => state.openJoy);

  function handleClick() {
    const launch = () => openJoy(intent);
    if (deferLaunch) deferLaunch(launch);
    else launch();
  }

  return (
    <Button
      ref={ref}
      type="button"
      variant="link"
      aria-haspopup="dialog"
      className={cn("h-auto rounded-none border-0 p-0 font-normal text-inherit hover:no-underline", className)}
      onClick={handleClick}
    >
      {children ?? (
        <>
          {label}
          <ArrowUpRight aria-hidden="true" strokeWidth={1.6} />
        </>
      )}
    </Button>
  );
}
