import { expect, test } from "vitest";

import { createJoyStore, selectIsJoyOpen } from "./joy-store";

test("Talk to Joy and Get a quote open the same dialog with different intents", () => {
  const store = createJoyStore();
  const { openJoy } = store.getState();
  expect(selectIsJoyOpen(store.getState())).toBe(false);

  openJoy();
  expect(selectIsJoyOpen(store.getState())).toBe(true);
  expect(store.getState().intent).toEqual({ type: "chat" });

  openJoy({ type: "quote" });
  expect(store.getState().intent).toEqual({ type: "quote" });
});

test("closing Joy clears the selected record and preserves the conversation", () => {
  const store = createJoyStore();
  const { openJoy, closeJoy, setActiveConversationId } = store.getState();
  setActiveConversationId("conversation-1");
  openJoy({ type: "visit", appointmentId: "visit-1" });
  closeJoy();

  expect(selectIsJoyOpen(store.getState())).toBe(false);
  expect(store.getState().activeConversationId).toBe("conversation-1");

  openJoy();
  expect(store.getState().intent).toEqual({ type: "chat" });
});

test("separate instances and a session reset keep customer state isolated", () => {
  const store = createJoyStore();
  const { openJoy, setActiveConversationId, resetJoy } = store.getState();
  openJoy({ type: "review-quote", quoteId: "quote-1" });
  setActiveConversationId("conversation-1");

  const initial = { intent: null, activeConversationId: null };
  expect(createJoyStore().getState()).toMatchObject(initial);
  resetJoy();
  expect(store.getState()).toMatchObject(initial);
});
