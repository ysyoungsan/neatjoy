"""Shared entry point for creating Tickets, including system requests."""

from collections.abc import Callable
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.db.models.ticket import Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.repositories.recovery import RecoveryRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.queue_message import MESSAGE_SCHEMA_VERSION, TicketCreated
from backend_core.schemas.reconciliation import RECONCILIATION_TYPE, ReconciliationRequest
from backend_core.schemas.ticket import TicketRequest


class TicketService:
    """Use inside the caller's transaction, after authorising the business request.

    Callers supply a scoped request key and trusted references. Never let a
    client select an internal Ticket type or pass arbitrary database IDs.
    """

    def __init__(self, session: Session, *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self._session = session
        self._tickets = TicketRepository(session)
        self._messaging = messaging

    def create_ticket(
        self, *, ticket_type_key: str, request_key: str, request_json: dict,
        **references: UUID | None,
    ) -> Ticket:
        if ticket_type_key == RECONCILIATION_TYPE:
            raise ValueError("Use create_reconciliation_ticket to verify the interruption")
        return self._accept(TicketRequest(
            ticket_type_key=ticket_type_key, request_key=request_key,
            request_json=request_json, **references,
        ))

    def _accept(self, request: TicketRequest) -> Ticket:
        # Replays keep their original version, even after a type is retired.
        existing = self._tickets.find_request(request)
        if existing is not None:
            return existing
        ticket_type_id = self._tickets.active_type_id(request.ticket_type_key)
        ticket = self._tickets.insert_ticket(request, ticket_type_id)
        if ticket is None:
            # A concurrent insert won. Verify its committed request without publishing again.
            existing = self._tickets.find_request(request)
            if existing is None:
                raise RuntimeError("Concurrent Ticket creation requires a fresh transaction")
            return existing

        PgmqRepository(self._session, self._messaging).send(
            self._messaging.execution_queue,
            TicketCreated(schema_version=MESSAGE_SCHEMA_VERSION, message_type="ticket_created", ticket_id=ticket.id),
        )
        return ticket

    def create_reconciliation_ticket(
        self, *, ticket_id: UUID, block_id: UUID, initiated_by: Literal["system", "owner"],
        owner_id: UUID | None = None, verify_owner: Callable[[Session, UUID, UUID], bool] | None = None,
    ) -> Ticket | None:
        """Request one investigation per block. Return None for stale or ineligible work.

        The backend selects the initiator and verifies owner access locally, even
        on a replay. Never accept the interrupted execution IDs from the client.
        """
        if not isinstance(ticket_id, UUID) or not isinstance(block_id, UUID):
            raise TypeError("ticket_id and block_id must be UUIDs")
        if initiated_by == "owner":
            if (not isinstance(owner_id, UUID) or verify_owner is None
                    or verify_owner(self._session, owner_id, ticket_id) is not True):
                raise PermissionError("Owner authorisation required")
        elif initiated_by != "system" or owner_id is not None:
            raise ValueError("Invalid reconciliation initiator")

        blocks = ExecutionBlockRepository(self._session)
        block = blocks.get_execution_block(ticket_id, for_update=True)
        if (block is None or block.id != block_id or block.source_step_run_id is None
                or block.policy == "retry" or (block.policy == "manual" and initiated_by != "owner")):
            return None
        progress = self._tickets.current_job_progress(ticket_id, block.job_id)
        if progress.ticket.type == RECONCILIATION_TYPE:
            raise ValueError("An interrupted reconciliation Ticket requires direct owner review")
        source = RecoveryRepository(self._session).reconciliation_source(block, progress)
        if source is None:
            return None
        blocks.verify_execution_block(ticket_id, block)

        # Both paths hold the same source lock. Preserve the first initiator
        # while checking every source ID through normal Ticket idempotency.
        key = f"{RECONCILIATION_TYPE}:{block.id}"
        existing = self._tickets.request_data(key)
        if existing is not None:
            original = ReconciliationRequest.model_validate(existing)
            initiated_by, owner_id = original.initiated_by, original.owner_id
        request = ReconciliationRequest(
            source_ticket_id=ticket_id, source_job_id=block.job_id, source_job_attempt_id=source.owner.id,
            source_step_run_id=block.source_step_run_id, execution_block_id=block.id,
            initiated_by=initiated_by, owner_id=owner_id,
        )
        return self._accept(TicketRequest(
            ticket_type_key=RECONCILIATION_TYPE, request_key=key,
            request_json=request.model_dump(mode="json", exclude_none=True),
        ))
