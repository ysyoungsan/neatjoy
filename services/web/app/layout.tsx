import type { Metadata } from "next";
import type { ReactNode } from "react";

import { JoyStoreProvider } from "@/components/joy/joy-store-provider";

import "./globals.css";

export const metadata: Metadata = {
  title: "NeatJoy",
  description: "Residential bathroom cleaning in north-west Sydney.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en-AU">
      <body>
        <JoyStoreProvider>{children}</JoyStoreProvider>
      </body>
    </html>
  );
}
