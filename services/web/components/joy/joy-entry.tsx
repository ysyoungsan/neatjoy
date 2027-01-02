"use client";

import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { joyEntry } from "@/content/joy";
import { selectIsJoyOpen, useJoyStore } from "@/lib/joy/joy-store";

// A temporary entry point while the conversation UI is being built.
export function JoyEntry() {
  const isOpen = useJoyStore(selectIsJoyOpen);
  const type = useJoyStore((state) => state.intent?.type);
  const closeJoy = useJoyStore((state) => state.closeJoy);
  const copy = joyEntry[type === "quote" || type === "sign-in" ? type : "chat"];

  return (
    <Dialog open={isOpen} onOpenChange={(open) => { if (!open) closeJoy(); }}>
      <DialogContent className="gap-5 rounded-2xl bg-forest p-9 text-on-forest sm:max-w-md">
        <span className="text-base font-semibold text-lime-leaf">{joyEntry.name}</span>
        <DialogTitle className="text-4xl font-normal tracking-tight">{copy.title}</DialogTitle>
        <DialogDescription className="text-base leading-relaxed text-on-forest/85">
          {copy.description}
        </DialogDescription>
      </DialogContent>
    </Dialog>
  );
}
