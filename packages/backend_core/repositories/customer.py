from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend_core.db.models.customer import Customer
from backend_core.db.models.customer_property import CustomerProperty
from backend_core.db.models.property import Property
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.schemas.conversation import PropertyOption


class CustomerEmailConflict(ValueError):
    """The verified email is already linked to another customer."""


class CustomerNameRequired(ValueError):
    """The verified identity has no profile and needs a name to create one."""


class CustomerRepository:
    def __init__(self, session: Session):
        self._session = session

    def list_properties(self, customer_id: UUID, *, limit: int, offset: int) -> list[PropertyOption]:
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("Expected a positive limit and non-negative offset")
        rows = self._session.execute(
            select(
                CustomerProperty.id.label("customer_property_id"), Property.street_address,
                Property.suburb, Property.region, Property.postcode, Property.country_code,
            )
            .join_from(CustomerProperty, Property, CustomerProperty.property_id == Property.id)
            .where(CustomerProperty.customer_id == customer_id)
            .order_by(Property.suburb, Property.street_address, CustomerProperty.id)
            .limit(limit).offset(offset)
        )
        return [PropertyOption.model_validate(row) for row in rows]

    def property_location(self, customer_id: UUID, customer_property_id: UUID) -> tuple[str, str]:
        row = self._session.execute(
            select(Property.country_code, Property.postcode)
            .join(CustomerProperty, CustomerProperty.property_id == Property.id)
            .where(CustomerProperty.id == customer_property_id, CustomerProperty.customer_id == customer_id)
        ).one_or_none()
        if row is None:
            raise PermissionError("Customer property access required")
        return row.country_code, row.postcode

    def lock_customer_property(self, customer_id: UUID, customer_property_id: UUID) -> None:
        """Keep the customer's property link stable through selection or confirmation."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        link = self._session.scalar(select(CustomerProperty.id).where(
            CustomerProperty.id == customer_property_id, CustomerProperty.customer_id == customer_id,
        ).with_for_update())
        if link is None:
            raise PermissionError("Customer property access required")

    def get_by_auth_user_id(self, auth_user_id: UUID) -> Customer | None:
        return self._session.scalar(
            select(Customer)
            .where(Customer.auth_user_id == auth_user_id)
            .execution_options(populate_existing=True)
        )

    def get_or_create(self, identity: VerifiedIdentity, *, name: str | None = None) -> Customer:
        """Require a name only on first sign-in. Leave existing profiles unchanged."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

        name = name.strip() if name else None
        if name:
            customer = self._session.scalar(
                insert(Customer)
                .values(auth_user_id=identity.auth_user_id, email=identity.email, name=name)
                .on_conflict_do_nothing()
                .returning(Customer)
            )
            if customer is not None:
                return customer

        # Either unique key can conflict. Only the verified user ID proves identity.
        customer = self.get_by_auth_user_id(identity.auth_user_id)
        if customer is not None:
            return customer
        if not name:
            raise CustomerNameRequired("A name is required for a new customer")
        raise CustomerEmailConflict("Email is already linked to another customer")
