"""Short, independent transactions for either Ticket queue."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event

from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.database import Database
from backend_core.notifications import PostgresListener
from backend_core.repositories.pgmq import PgmqRepository, QueueDelivery


class TicketQueue:
    def __init__(
        self, database: Database, messaging: MessagingConfig, *, name: str, channel: str, timeout_seconds: int,
    ):
        self._database = database
        self._messaging = messaging
        self._name = name
        self._channel = channel
        self._timeout = timeout_seconds

    def listen(self, *, wake: Event, stop: Event) -> None:
        listener = PostgresListener(self._database.engine, self._messaging, channel=self._channel)
        listener.run(wake=wake, stop=stop)

    def read(self) -> list[QueueDelivery]:
        with self.transaction() as session:
            return PgmqRepository(session, self._messaging).read(self._name)

    def acknowledge(self, delivery: QueueDelivery) -> None:
        if delivery.queue_name != self._name:
            raise ValueError("Delivery belongs to a different queue")
        # Another consumer may already have acknowledged a redelivery.
        with self.transaction() as session:
            repository = PgmqRepository(session, self._messaging)
            if delivery.message is None:
                repository.archive(delivery)
            else:
                repository.delete(delivery)

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self._database.session() as session, session.begin():
            self._database.set_transaction_timeout(session, self._timeout)
            yield session
