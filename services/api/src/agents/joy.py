from pathlib import Path

from agents import Agent, TResponseInputItem

from backend_core.schemas.conversation import JoyReply, MessageResult, PendingTurn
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

    async def reply(self, turn: PendingTurn, *, is_guest: bool) -> JoyReply:
        """The caller supplies the verified visitor status separately from the conversation."""
        if type(is_guest) is not bool:
            raise TypeError("Visitor status must be a boolean")
        visitor = "guest" if is_guest else "signed-in customer"
        agent = Agent(
            name="Joy",
            instructions=self._instructions.replace("{visitor}", visitor),
            output_type=JoyReply,
        )
        result = await self._client.run(agent, self._messages(turn))
        reply = JoyReply.model_validate(result.final_output)
        if not is_guest and reply.action == "request_sign_in":
            raise ValueError("Joy cannot request sign-in from an authenticated customer")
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
                "content": self._text(message),
            })
            last_sequence = message.sequence_no
        return messages

    @staticmethod
    def _text(message: MessageResult) -> str:
        blocks = message.content_json.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("Message has no content blocks")

        parts = []
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
        if not parts:
            raise ValueError("Message has no readable text")
        return "\n".join(parts)
