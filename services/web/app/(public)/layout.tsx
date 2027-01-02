import type { ReactNode } from "react";

import { JoyEntry } from "@/components/joy/joy-entry";

import { Header } from "./_components/header";

export default function PublicLayout({ children }: { children: ReactNode }) {
  return (
    <>
      <Header />
      <main id="top">{children}</main>
      <JoyEntry />
    </>
  );
}
