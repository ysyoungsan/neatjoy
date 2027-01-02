"""Shared Ticket queues. The caller owns the session and transaction."""

from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.schemas.queue_message import (
    TICKET_EVENT_MESSAGE,
    TICKET_EXECUTION_MESSAGE,
    TicketEventMessage,
    TicketExecutionMessage,
)


@dataclass(frozen=True)
class QueueDelivery:
    """A missing message means the body failed validation and can still be archived."""

    queue_name: str
    message_id: int
    read_count: int
    enqueued_at: datetime
    visible_at: datetime
    message: TicketExecutionMessage | TicketEventMessage | None


class PgmqRepository:
    """Send and receive typed messages on the two configured Ticket queues."""

    def __init__(self, session: Session, config: MessagingConfig):
        self._session = session
        self._config = config

    def _adapter(self, queue: str):
        if queue == self._config.execution_queue:
            return TICKET_EXECUTION_MESSAGE
        if queue == self._config.events_queue:
            return TICKET_EVENT_MESSAGE
        raise ValueError("Unknown PGMQ queue")

    def send(self, queue: str, message: TicketExecutionMessage | TicketEventMessage) -> int:
        body = self._adapter(queue).validate_python(message)
        return self._session.execute(
            text("SELECT pgmq.send(:queue, CAST(:body AS jsonb))"),
            {"queue": queue, "body": body.model_dump_json()},
        ).scalar_one()

    def read(self, queue: str) -> list[QueueDelivery]:
        """Reserve one batch. Commit the read before processing the deliveries."""
        adapter = self._adapter(queue)
        rows = self._session.execute(
            text("""
                SELECT msg_id, read_ct, enqueued_at, vt, message
                FROM pgmq.read(:queue, :timeout, :batch_size)
            """),
            {
                "queue": queue,
                "timeout": self._config.visibility_timeout_seconds,
                "batch_size": self._config.batch_size,
            },
        )
        deliveries = []
        for row in rows:
            try:
                message = adapter.validate_python(row.message)
            except ValidationError:
                # Keep the ID so one bad message cannot block the rest of the batch.
                message = None
            deliveries.append(QueueDelivery(
                queue_name=queue, message_id=row.msg_id, read_count=row.read_ct,
                enqueued_at=row.enqueued_at, visible_at=row.vt, message=message,
            ))
        return deliveries

    def delete(self, delivery: QueueDelivery) -> bool:
        return self._session.execute(
            text("SELECT pgmq.delete(:queue, :message_id)"), self._message_params(delivery),
        ).scalar_one()

    def archive(self, delivery: QueueDelivery) -> bool:
        return self._session.execute(
            text("SELECT pgmq.archive(:queue, :message_id)"), self._message_params(delivery),
        ).scalar_one()

    def _message_params(self, delivery: QueueDelivery) -> dict[str, str | int]:
        # IDs are unique only within a queue. Recheck its name before acknowledging.
        self._adapter(delivery.queue_name)
        if type(delivery.message_id) is not int or not 0 < delivery.message_id < 2**63:
            raise ValueError("Expected a positive PGMQ message ID")
        return {"queue": delivery.queue_name, "message_id": delivery.message_id}
