import asyncio
from uuid import UUID

from agents.exceptions import AgentsException
from openai import OpenAIError

from backend_core.repositories.conversation import BookingRevisionConflict
from backend_core.repositories.message import MessageConflict
from backend_core.schemas.conversation import ConversationTurn
from backend_core.services.conversation_service import ConversationService
from src.agents.joy import JoyAgent


class JoyUnavailable(Exception):
    """The saved customer message can be retried with its original key."""


class JoyService:
    """Coordinate a conversation turn for a verified guest or customer."""

    def __init__(self, conversations: ConversationService, agent: JoyAgent):
        self._conversations = conversations
        self._agent = agent

    def submit_message(
        self, conversation_id: UUID, *, text: str, client_message_key: str,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        reply_to_message_id: UUID | None = None,
    ) -> ConversationTurn:
        turn = self._conversations.start_turn(
            conversation_id, text=text, client_message_key=client_message_key,
            customer_id=customer_id, guest_session_id=guest_session_id,
            reply_to_message_id=reply_to_message_id, history_limit=self._agent.history_limit,
        )
        if isinstance(turn, ConversationTurn):
            return turn

        # The customer message is committed. No database session stays open while Joy runs.
        try:
            reply = asyncio.run(self._agent.reply(turn, is_guest=guest_session_id is not None))
        except (TimeoutError, OpenAIError, AgentsException, ValueError):
            raise JoyUnavailable("Joy could not generate a reply") from None

        try:
            return self._conversations.save_assistant_reply(
                conversation_id, turn.customer_message.id, reply=reply, booking_update=turn.booking_update,
                customer_id=customer_id, guest_session_id=guest_session_id,
            )
        except (BookingRevisionConflict, MessageConflict):
            raise
        except (LookupError, ValueError):
            if turn.booking_update is None:
                raise
            raise JoyUnavailable("Joy could not save the booking changes") from None
