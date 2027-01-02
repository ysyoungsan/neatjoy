import { afterEach, expect, test } from "vitest";

import { selectIsJoyOpen, useJoyStore } from "./joy-store";

afterEach(() => {
  useJoyStore.setState(useJoyStore.getInitialState(), true);
});

test("Talk to Joy and Get a quote open the same dialog with different intents", () => {
  const { openJoy } = useJoyStore.getState();
  expect(selectIsJoyOpen(useJoyStore.getState())).toBe(false);

  openJoy();
  expect(selectIsJoyOpen(useJoyStore.getState())).toBe(true);
  expect(useJoyStore.getState().intent).toEqual({ type: "chat" });

  openJoy({ type: "quote" });
  expect(useJoyStore.getState().intent).toEqual({ type: "quote" });
});

test("closing Joy clears the selected record and preserves the conversation", () => {
  const { openJoy, closeJoy, setActiveConversationId } = useJoyStore.getState();
  setActiveConversationId("conversation-1");
  openJoy({ type: "visit", appointmentId: "visit-1" });
  closeJoy();

  expect(selectIsJoyOpen(useJoyStore.getState())).toBe(false);
  expect(useJoyStore.getState().activeConversationId).toBe("conversation-1");

  openJoy();
  expect(useJoyStore.getState().intent).toEqual({ type: "chat" });
});

test("resetting Joy clears the launch intent and active conversation", () => {
  const { openJoy, setActiveConversationId, resetJoy } = useJoyStore.getState();
  openJoy({ type: "review-quote", quoteId: "quote-1" });
  setActiveConversationId("conversation-1");

  resetJoy();
  expect(useJoyStore.getState()).toMatchObject({ intent: null, activeConversationId: null });
});
