import { createStore } from "zustand/vanilla";

export type JoyIntent =
  | { type: "chat" | "quote" | "booking" | "sign-in" }
  | { type: "review-quote"; quoteId: string }
  | { type: "visit"; appointmentId: string }
  | { type: "recurring"; serviceId: string };

export type JoyState = {
  intent: JoyIntent | null;
  activeConversationId: string | null;
  openJoy: (intent?: JoyIntent) => void;
  closeJoy: () => void;
  setActiveConversationId: (id: string | null) => void;
  resetJoy: () => void;
};

export function selectIsJoyOpen(state: JoyState) {
  return state.intent !== null;
}

export function createJoyStore() {
  const initialState = { intent: null, activeConversationId: null };

  return createStore<JoyState>()((set) => ({
    ...initialState,
    openJoy: (intent = { type: "chat" }) => set({ intent }),
    // Dismissing the dialog keeps the conversation available to resume.
    closeJoy: () => set({ intent: null }),
    setActiveConversationId: (id) => set({ activeConversationId: id }),
    resetJoy: () => set(initialState),
  }));
}
