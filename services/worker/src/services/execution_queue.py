"""Short, independent transactions for the Worker's PGMQ deliveries."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event

from backend_core.database import Database
from backend_core.notifications import PostgresListener
from backend_core.repositories.pgmq import PgmqRepository, QueueDelivery
from config import WorkerConfig


class ExecutionQueue:
    def __init__(self, database: Database, config: WorkerConfig):
        self._database = database
        self._messaging = config.messaging
        self._timeout = config.database_timeout_seconds

    def listen(self, *, wake: Event, stop: Event) -> None:
        listener = PostgresListener(
            self._database.engine, self._messaging, channel=self._messaging.ready_channel,
        )
        listener.run(wake=wake, stop=stop)

    def read(self) -> list[QueueDelivery]:
        with self._repository() as repository:
            return repository.read(self._messaging.execution_queue)

    def acknowledge(self, delivery: QueueDelivery) -> None:
        # Another Worker may already have acknowledged a redelivery.
        with self._repository() as repository:
            if delivery.message is None:
                repository.archive(delivery)
            else:
                repository.delete(delivery)

    @contextmanager
    def _repository(self) -> Iterator[PgmqRepository]:
        with self._database.session() as session, session.begin():
            self._database.set_transaction_timeout(session, self._timeout)
            yield PgmqRepository(session, self._messaging)
