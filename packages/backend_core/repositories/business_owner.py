from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models.business_owner import BusinessOwner


class BusinessOwnerRepository:
    """Read manually provisioned owners. The application cannot grant access."""

    def __init__(self, session: Session):
        self._session = session

    def get_active_by_auth_user_id(self, auth_user_id: UUID) -> BusinessOwner | None:
        return self._session.scalar(
            select(BusinessOwner)
            .where(BusinessOwner.auth_user_id == auth_user_id, BusinessOwner.is_active)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def can_review_ticket(session: Session, owner_id: UUID, _ticket_id: UUID) -> bool:
        """Recheck active status in the decision transaction. NeatJoy has one business."""
        return session.scalar(select(BusinessOwner.is_active).where(BusinessOwner.id == owner_id)) is True
