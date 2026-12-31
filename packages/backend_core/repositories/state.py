"""Immutable State snapshots for one Ticket at a time."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models.state import State
from backend_core.db.models.ticket import Ticket
from backend_core.schemas.state import StateData


class StateRepository:
    """Writers must lock the Ticket before reading and keep it until commit.

    The caller owns the transaction. PostgreSQL also enforces consecutive
    versions and rejects changes to existing snapshots.
    """

    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def latest_id_for_ticket():
        """Join only the most recent snapshot in a Ticket query."""
        return (
            select(State.id).where(State.ticket_id == Ticket.id)
            .order_by(State.version.desc()).limit(1).correlate(Ticket).scalar_subquery()
        )

    def latest(self, ticket_id: UUID) -> State | None:
        return self._session.scalar(
            select(State)
            .where(State.ticket_id == ticket_id)
            .order_by(State.version.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )

    def at_version(self, ticket_id: UUID, version: int) -> State | None:
        """Read historical evidence, never use it as the current version guard."""
        return self._session.scalar(
            select(State).where(State.ticket_id == ticket_id, State.version == version)
            .execution_options(populate_existing=True)
        )

    def require_current(self, ticket_id: UUID, expected_version: int) -> State:
        """Compare against the latest snapshot, even if an older version exists."""
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("expected_state_version must be a positive integer")
        current = self.latest(ticket_id)
        if current is None:
            raise LookupError("State not found")
        if current.version != expected_version:
            raise ValueError("State version mismatch")
        return current

    def stage_initial(self, progress: StateData) -> State:
        """Stage version 1 under the Ticket lock together with its planned Jobs."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        progress.require_initial()
        snapshot = State(ticket_id=progress.ticket.id, version=1, data=progress.model_dump(mode="json"))
        self._session.add(snapshot)
        return snapshot

    def stage_next(self, current: State, progress: StateData) -> State:
        """Stage a complete snapshot alongside the caller's execution changes."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        if current.ticket_id != progress.ticket.id:
            raise ValueError("State Ticket mismatch")
        snapshot = State(
            ticket_id=current.ticket_id,
            version=current.version + 1,
            data=progress.model_dump(mode="json"),
        )
        self._session.add(snapshot)
        return snapshot
