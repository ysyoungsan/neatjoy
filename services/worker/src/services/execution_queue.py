"""Bind the Worker to its execution queue and notification channel."""

from backend_core.database import Database
from backend_core.services.ticket_queue import TicketQueue
from config import WorkerConfig


class ExecutionQueue(TicketQueue):
    def __init__(self, database: Database, config: WorkerConfig):
        messaging = config.messaging
        super().__init__(
            database, messaging, name=messaging.execution_queue, channel=messaging.ready_channel,
            timeout_seconds=config.database_timeout_seconds,
        )
