import asyncio
import logging
from collections.abc import Callable
from functools import partial
from uuid import UUID

from agents.exceptions import AgentsException
from openai import OpenAIError

from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed
from backend_core.repositories.message import MessageConflict
from backend_core.schemas.conversation import ConversationTurn
from backend_core.services.conversation_service import ConversationService
from src.agents.joy import JoyAgent
from src.agents.tools.booking import BookingHistoryTools, BookingTools

logger = logging.getLogger(__name__)


class JoyUnavailable(Exception):
    """The saved customer message can be retried with its original key."""


class JoyService:
    """Coordinate a conversation turn for a verified guest or customer."""

    def __init__(
        self, conversations: ConversationService, agent: JoyAgent, *,
        history_tools: Callable[[UUID, UUID], BookingHistoryTools] | None = None,
    ):
        self._conversations = conversations
        self._agent = agent
        self._history_tools = history_tools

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

        # Bind verified ownership outside the model. A general chat never needs booking rules.
        load_booking = partial(
            self._conversations.get_booking_context, conversation_id, booking_revision=turn.booking_revision,
            customer_id=customer_id, guest_session_id=guest_session_id,
        )
        history = None
        if customer_id is not None and guest_session_id is None and self._history_tools is not None:
            history = self._history_tools(customer_id, conversation_id)
        booking = BookingTools(turn, load_booking, history=history)
        try:
            reply = asyncio.run(self._agent.reply(turn, is_guest=guest_session_id is not None, booking=booking))
        except (BookingRevisionConflict, ConversationClosed):
            raise
        except (TimeoutError, OpenAIError, AgentsException, ValueError) as error:
            # The SDK wraps errors raised by a tool. Keep Flask's ownership and conflict responses.
            if isinstance(error, AgentsException) and isinstance(
                error.__cause__, (BookingRevisionConflict, ConversationClosed, PermissionError),
            ):
                raise error.__cause__ from None
            logger.warning("Joy reply generation failed (%s).", type(error).__name__)
            raise JoyUnavailable("Joy could not generate a reply") from None

        try:
            return self._conversations.save_assistant_reply(
                conversation_id, turn.customer_message.id, reply=reply, booking_update=turn.booking_update,
                expected_booking_revision=turn.booking_revision if reply.is_booking_action else booking.expected_revision,
                customer_id=customer_id, guest_session_id=guest_session_id,
            )
        except (BookingRevisionConflict, MessageConflict):
            raise
        except (LookupError, ValueError):
            if turn.booking_update is None and not reply.is_booking_action:
                raise
            raise JoyUnavailable("Joy could not save the booking changes") from None
