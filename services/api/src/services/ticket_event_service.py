"""Route refresh notifications to the current Flask process's live connections."""

from collections import deque
from collections.abc import Callable, Generator
from threading import Condition, Lock
from time import monotonic, time
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.ticket_event import TicketEventRepository, TicketRecipient
from backend_core.schemas.queue_message import TicketEventMessage
from src.config import TicketEventConfig
from src.schemas import SSE_EVENT, SyncEvent


_SYNC = SyncEvent(schema_version=1).encode()
_HEARTBEAT = ": heartbeat\n\n"


class _Connection:
    """One bounded buffer per tab. Publishing never waits for the browser to read."""

    def __init__(self, size: int):
        self._pending = deque[str](maxlen=size)
        self._ready = Condition()

    def push(self, frame: str) -> None:
        with self._ready:
            if frame == _SYNC or len(self._pending) == self._pending.maxlen:
                self._pending.clear()
                frame = _SYNC
            self._pending.append(frame)
            self._ready.notify()

    def receive(self, timeout: float) -> str:
        with self._ready:
            if self._ready.wait_for(lambda: bool(self._pending), timeout):
                return self._pending.popleft()
            return _HEARTBEAT


class TicketEventService:
    def __init__(self, config: TicketEventConfig, session_factory: Callable[[], Session]):
        self._config = config
        self._session_factory = session_factory
        self._connections: dict[TicketRecipient, set[_Connection]] = {}
        self._lock = Lock()

    def subscribe(
        self, recipient: TicketRecipient, *, expires_at: float | None = None,
    ) -> Generator[str, None, None]:
        """Stream for a verified recipient until disconnect, timeout or token expiry (Unix seconds)."""
        if recipient.role not in ("customer", "owner") or not isinstance(recipient.id, UUID):
            raise ValueError("A customer or owner identity is required")
        lifetime = self._config.connection_timeout_seconds
        if expires_at is not None:
            lifetime = min(lifetime, expires_at - time())
        if lifetime <= 0:
            return
        deadline = monotonic() + lifetime
        connection = _Connection(self._config.queue_size)
        with self._lock:
            self._connections.setdefault(recipient, set()).add(connection)
        try:
            # Register before the initial refresh so changes during that refresh are queued.
            yield _SYNC
            while (remaining := deadline - monotonic()) > 0:
                frame = connection.receive(min(remaining, self._config.heartbeat_seconds))
                if monotonic() >= deadline:
                    return
                yield frame
        finally:
            with self._lock:
                connections = self._connections[recipient]
                connections.remove(connection)
                if not connections:
                    del self._connections[recipient]

    def on_ticket_updated(self, sender, *, recipient: TicketRecipient, message: TicketEventMessage) -> None:
        # Validate the public fields independently of the queue contract.
        event = SSE_EVENT.validate_python(message.model_dump())
        self._publish(recipient, event.encode())

    def sync_after_decision(self, actor: TicketRecipient) -> None:
        if actor.role == "customer":
            self._publish(actor, _SYNC)
            return
        if actor.role != "owner":
            raise ValueError("Unknown Approval decision maker")
        with self._lock:
            if not any(recipient.role == "owner" for recipient in self._connections):
                return
        # The review disappears from every active owner's list, including the deciding owner.
        with self._session_factory() as session:
            owners = TicketEventRepository(session).active_owners()
        for owner in owners:
            self._publish(owner, _SYNC)

    def _publish(self, recipient: TicketRecipient, frame: str) -> None:
        with self._lock:
            connections = tuple(self._connections.get(recipient, ()))
        for connection in connections:
            connection.push(frame)
