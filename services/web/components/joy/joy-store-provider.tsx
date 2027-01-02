"use client";

import { createContext, useContext, useState, type ReactNode } from "react";
import { useStore } from "zustand";

import { createJoyStore, type JoyState } from "@/lib/joy/joy-store";

const JoyStoreContext = createContext<ReturnType<typeof createJoyStore> | null>(null);

export function JoyStoreProvider({ children }: { children: ReactNode }) {
  const [store] = useState(createJoyStore);

  return <JoyStoreContext.Provider value={store}>{children}</JoyStoreContext.Provider>;
}

export function useJoyStore<T>(selector: (state: JoyState) => T): T {
  const store = useContext(JoyStoreContext);
  if (!store) throw new Error("useJoyStore must be used within JoyStoreProvider");

  return useStore(store, selector);
}
