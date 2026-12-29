"""Ticket execution block persistence; recovery authorisation is external."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models.ticket import Ticket
from backend_core.schemas.execution_block import ExecutionBlock


class ExecutionBlockRepository:
    """Manage the durable execution guard independently of State.

    All methods require a caller-owned transaction. Mutations acquire the
    Ticket row lock before reading or writing the block and flush without
    committing. Roll back the transaction on error. Only trusted internal
    recovery/coordinator code should call the mutation methods: this class
    does not establish recovery authority, verify leases or business effects,
    validate reference ownership, or persist recovery accounting/audit.
    """

    def __init__(self, session: Session):
        self._session = session

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    def _load_ticket(
        self, ticket_id: UUID, *, for_update: bool,
    ) -> tuple[Ticket, bool]:
        """Refresh the Ticket and obtain the database's SQL NULL predicate.

        Do not infer block presence from truthiness or JSON decoding. Even a
        malformed non-null value must block, and a missing Ticket is distinct
        from an existing unblocked Ticket.
        """
        query = (
            select(Ticket, Ticket.execution_block.is_not(None).label("is_blocked"))
            .where(Ticket.id == ticket_id)
            .execution_options(populate_existing=True)
        )
        if for_update:
            query = query.with_for_update()

        row = self._session.execute(query).one_or_none()
        if row is None:
            raise LookupError("Ticket not found")

        return row.Ticket, row.is_blocked

    @staticmethod
    def _validate_block(block: ExecutionBlock) -> ExecutionBlock:
        if not isinstance(block, ExecutionBlock):
            raise TypeError("block must be ExecutionBlock")
        # Revalidate even an existing model (model_copy and nested mutation
        # can bypass initial validation). Return an independent snapshot.
        return ExecutionBlock.model_validate(block.model_dump(mode="python"))

    def get_execution_block(
        self, ticket_id: UUID, *, for_update: bool = False,
    ) -> ExecutionBlock | None:
        """Read and validate a block, or return None for SQL NULL only.

        The default unlocked read is for discovery, not authorisation. Use
        for_update=True in the final recovery transaction to retain the
        Ticket lock while verifying resolution and staging related changes.
        Invalid persisted JSON raises a validation error, never an unblocked
        result. Legacy blocks retain a missing ID on read. A legacy block
        cannot identify a specific interruption for automatic recovery.
        Repair of corrupt data is outside this repository.
        """
        self._require_transaction()
        ticket, has_block = self._load_ticket(ticket_id, for_update=for_update)
        if not has_block:
            return None
        return ExecutionBlock.model_validate(ticket.execution_block)

    def set_execution_block(
        self, ticket_id: UUID, block: ExecutionBlock,
    ) -> ExecutionBlock:
        """Establish a block only if the locked Ticket is unblocked.

        Reject all existing blocks, including identical or invalid ones.
        The caller must verify the authority to block the Ticket in this
        transaction and must stage any required execution history/audit in
        the same transaction. The caller supplies a fresh block UUID and
        created_at; both are retained.
        """
        validated = self.stage_execution_block(ticket_id, block)
        self._session.flush()
        return validated

    def stage_execution_block(
        self, ticket_id: UUID, block: ExecutionBlock,
    ) -> ExecutionBlock:
        """Stage a new block without flushing or committing.

        Apply the same non-overwrite guard as set_execution_block. Use this
        in a coordinated recovery transaction so the block and execution
        history can be flushed together. Caller must commit or roll back
        the entire transition; this method grants no recovery authority.
        Stage the block before other writes (ORM queries may autoflush).
        The caller must supply a fresh UUID for this generation; the
        repository never assigns one implicitly or reuses a legacy block ID.
        """
        self._require_transaction()
        validated = self._validate_block(block)
        if validated.id is None:
            raise ValueError("New execution block requires an explicit id")
        ticket, has_block = self._load_ticket(ticket_id, for_update=True)
        if has_block:
            raise ValueError("Ticket already has an execution block")

        ticket.execution_block = validated.model_dump(mode="json")
        return validated

    def clear_execution_block(
        self, ticket_id: UUID, expected_block: ExecutionBlock,
    ) -> None:
        """Clear only the expected persisted block under the Ticket lock.

        Compare the complete canonical JSON snapshot, including id and
        created_at. Legacy blocks without an id are compared in their old
        JSON shape; they remain suitable only for explicitly verified manual
        resolution. Noncanonical or corrupt blocks cannot be silently cleared.
        Equality is not proof of recovery authority. The recovery caller
        MUST verify the current block, ownership, evidence, and applicable
        resolution under the same Ticket lock/transaction before clearing.
        Never use a previously assessed snapshot alone to authorise clearing.
        Preserve diagnostics and recovery accounting in durable history before
        commit. Clearing is not itself permission to start or replay a Step.
        """
        self.stage_clear_execution_block(ticket_id, expected_block)
        self._session.flush()

    def stage_clear_execution_block(self, ticket_id: UUID, expected_block: ExecutionBlock) -> None:
        """Check the locked block before staging a repair and flush all changes together later."""
        ticket = self._require_expected_block(ticket_id, expected_block)
        # JSONB(none_as_null=True) on Ticket maps this to SQL NULL.
        ticket.execution_block = None

    def verify_execution_block(self, ticket_id: UUID, expected_block: ExecutionBlock) -> None:
        """Require the exact locked block to remain present without changing it.

        The caller still needs to verify ownership and evidence. Retain the lock and
        roll back the transaction if the block changed. Like clear, refuse
        noncanonical persisted JSON; do not rewrite it to match the snapshot.
        """
        with self._session.no_autoflush:
            self._require_expected_block(ticket_id, expected_block)

    def _require_expected_block(self, ticket_id: UUID, expected_block: ExecutionBlock) -> Ticket:
        """Shared exact block comparison for clear and retained-block guards."""
        self._require_transaction()
        expected = self._validate_block(expected_block).model_dump(mode="json")
        ticket, has_block = self._load_ticket(ticket_id, for_update=True)
        if not has_block:
            raise ValueError("Ticket has no execution block")
        # A pre-identity block was persisted with every old field but no id.
        # Allow only that exact legacy shape (or an explicit null id), not a
        # general comparison of re-normalised persisted data. In particular,
        # a missing ID cannot match a block with a real generation ID.
        if (expected["id"] is None and isinstance(ticket.execution_block, dict)
                and "id" not in ticket.execution_block):
            expected.pop("id")
        if ticket.execution_block != expected:
            raise ValueError("Ticket execution block has changed")

        return ticket
