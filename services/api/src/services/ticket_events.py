"""Consume Worker events and signal Flask after checking the saved records."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Event, Thread

from backend_core.config import MessagingConfig
from backend_core.database import Database
from backend_core.repositories.pgmq import QueueDelivery
from backend_core.repositories.ticket_event import TicketEventRepository
from backend_core.services.ticket_queue import TicketQueue
from blinker import Signal
from src.config import TicketEventConfig


logger = logging.getLogger(__name__)
ticket_updated = Signal()


class TicketEventConsumer:
    def __init__(
        self, database: Database, messaging: MessagingConfig, config: TicketEventConfig, *, notify: Callable,
    ):
        self._queue = TicketQueue(
            database, messaging, name=messaging.events_queue, channel=messaging.updated_channel,
            timeout_seconds=config.database_timeout_seconds,
        )
        self._poll_interval = config.poll_interval_seconds
        self._notify = notify

    @contextmanager
    def running(self) -> Iterator[None]:
        """Run for the server's lifetime, outside individual HTTP requests."""
        wake, stop = Event(), Event()
        listener = Thread(
            target=self._queue.listen, kwargs={"wake": wake, "stop": stop},
            name="ticket-updated-listener", daemon=True,
        )
        consumer = Thread(target=self._consume, args=(wake, stop), name="ticket-events", daemon=True)
        try:
            listener.start()
            consumer.start()
            yield
        finally:
            stop.set()
            wake.set()
            for thread in (consumer, listener):
                if thread.ident is not None:
                    thread.join()

    def _consume(self, wake: Event, stop: Event) -> None:
        # LISTEN signals on subscription and reconnect. Poll even if the listener is offline.
        while not stop.is_set():
            wake.wait(self._poll_interval)
            wake.clear()
            self._drain(stop)

    def _drain(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                deliveries = self._queue.read()
            except Exception as error:
                logger.error("Ticket event queue read failed (%s)", type(error).__name__)
                return
            if not deliveries:
                return
            for delivery in deliveries:
                if stop.is_set():
                    return
                self._process(delivery)

    def _process(self, delivery: QueueDelivery) -> None:
        try:
            if delivery.message is None:
                logger.warning("Invalid Ticket event %s", delivery.message_id)
            else:
                with self._queue.transaction() as session:
                    recipients = TicketEventRepository(session).recipients(delivery.message)
                # Release the connection before invoking any Flask subscribers.
                for recipient in recipients:
                    self._notify(recipient=recipient, message=delivery.message)
            self._queue.acknowledge(delivery)
        except Exception as error:
            # Leave the message for redelivery. Never log the body or private error details.
            logger.error("Ticket event %s failed (%s)", delivery.message_id, type(error).__name__)
