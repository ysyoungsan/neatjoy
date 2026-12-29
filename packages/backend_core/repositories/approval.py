"""Persist and verify decisions for the exact booking or Quote under review."""

import json
from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval, Ticket


class ApprovalRepository:
    """Lock approval requests in the caller's Ticket transaction."""

    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def owner_approval_id(ticket: Ticket, operation_key: str) -> UUID:
        """Bind retries and decisions to the same request and CustomerProperty link."""
        identity = json.dumps([operation_key, str(ticket.customer_property_id), ticket.request_json], sort_keys=True)
        return uuid5(ticket.id, identity)

    @staticmethod
    def timely_decision(request: Approval, now: datetime) -> bool:
        return (
            request.decision in ("approved", "declined")
            and request.decided_at is not None and request.requested_at <= request.decided_at <= now
            and (request.expires_at is None or request.decided_at < request.expires_at)
        )

    def matching_requests(self, request: Approval) -> list[Approval]:
        """Lock under the Ticket lock. Two matches are enough to reject ambiguity."""
        return list(self._session.scalars(select(Approval).where(
            Approval.ticket_id == request.ticket_id, Approval.target_type == request.target_type,
            Approval.target_id == request.target_id, Approval.decision_maker == request.decision_maker,
        ).limit(2).with_for_update()))
