from pathlib import Path

from agents import Agent, TResponseInputItem

from backend_core.schemas.conversation import JoyReply, PendingTurn
from src.agents.tools.booking import BookingTools
from src.clients.joy_client import JoyClient


class JoyAgent:
    """Generate one reply from a verified conversation without retaining its history."""

    def __init__(self, client: JoyClient):
        self._client = client
        self._instructions = Path(__file__).with_name("instructions.md").read_text(encoding="utf-8").strip()
        if "{visitor}" not in self._instructions:
            raise ValueError("Joy's instructions must include the {visitor} placeholder")

    @property
    def history_limit(self) -> int:
        return self._client.config.history_limit

    async def reply(self, turn: PendingTurn, *, is_guest: bool, booking: BookingTools | None = None) -> JoyReply:
        """The caller supplies the verified visitor status separately from the conversation."""
        if type(is_guest) is not bool:
            raise TypeError("Visitor status must be a boolean")
        visitor = "guest" if is_guest else "signed-in customer"
        agent = Agent(
            name="Joy",
            instructions=self._instructions.replace("{visitor}", visitor),
            output_type=JoyReply,
            tools=booking.tools() if booking is not None else [],
        )
        result = await self._client.run(agent, self._messages(turn))
        reply = JoyReply.model_validate(result.final_output)
        reply.validate_visitor(is_guest=is_guest)
        if reply.action == "review_booking" and (booking is None or not booking.ready_for_review):
            raise ValueError("Check booking readiness before offering review")
        return reply

    def _messages(self, turn: PendingTurn) -> list[TResponseInputItem]:
        current = turn.customer_message
        if current.role != "customer":
            raise ValueError("Joy requires an unanswered customer message")

        messages: list[TResponseInputItem] = []
        last_sequence = 0
        for message in turn.history[-self.history_limit:]:
            if message.conversation_id != current.conversation_id or message.sequence_no <= last_sequence:
                raise ValueError("Joy requires ordered messages from one conversation")
            messages.append({
                "role": "user" if message.role == "customer" else "assistant",
                "content": message.text,
            })
            last_sequence = message.sequence_no
        return messages
