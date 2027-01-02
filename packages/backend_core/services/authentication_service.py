"""Resolve a verified sign-in to a NeatJoy customer or business owner."""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.repositories.customer import CustomerRepository
from backend_core.repositories.guest_session import GuestSessionRepository
from backend_core.schemas.authentication import AccountAccess, VerifiedIdentity


class AuthenticationService:
    def __init__(
        self, session_factory: Callable[[], Session], verify_token: Callable[[str], VerifiedIdentity],
    ):
        self._session_factory = session_factory
        self._verify_token = verify_token

    def _customer_identity(self, access_token: str) -> VerifiedIdentity:
        identity = self._verify_token(access_token)
        if "otp" not in identity.authentication_methods:
            raise PermissionError("Customer email verification required")
        return identity

    def complete_customer_sign_in(
        self, access_token: str, *, name: str | None = None, guest_token: str | None = None,
    ) -> UUID:
        """Create or find the customer and transfer their guest history atomically."""
        identity = self._customer_identity(access_token)
        with self._session_factory() as session, session.begin():
            customer = CustomerRepository(session).get_or_create(identity, name=name)
            if guest_token is not None:
                GuestSessionRepository(session).transfer_conversations(guest_token=guest_token, customer_id=customer.id)
            return customer.id

    def require_customer(self, access_token: str) -> UUID:
        return self.require_customer_access(access_token).id

    def require_customer_access(self, access_token: str) -> AccountAccess:
        identity = self._customer_identity(access_token)
        with self._session_factory() as session, session.begin():
            customer = CustomerRepository(session).get_by_auth_user_id(identity.auth_user_id)
            if customer is None:
                raise PermissionError("Customer sign-in required")
            return AccountAccess(customer.id, identity.expires_at)

    def require_business_owner(self, access_token: str) -> UUID:
        return self.require_business_owner_access(access_token).id

    def require_business_owner_access(self, access_token: str) -> AccountAccess:
        identity = self._verify_token(access_token)
        if identity.assurance_level != "aal2" or not {"password", "totp"}.issubset(identity.authentication_methods):
            raise PermissionError("Owner password and MFA required")

        with self._session_factory() as session, session.begin():
            owner = BusinessOwnerRepository(session).get_active_by_auth_user_id(identity.auth_user_id)
            if owner is None:
                raise PermissionError("Active business owner required")
            return AccountAccess(owner.id, identity.expires_at)
