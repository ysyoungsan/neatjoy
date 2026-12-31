from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend_core.db.models.customer import Customer
from backend_core.db.models.customer_property import CustomerProperty
from backend_core.db.models.property import Property
from backend_core.db.models.ticket import Ticket
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.schemas.conversation import PropertyOption
from backend_core.schemas.property import PropertyRegistration


class CustomerEmailConflict(ValueError):
    """The verified email is already linked to another customer."""


class CustomerNameRequired(ValueError):
    """The verified identity has no profile and needs a name to create one."""


class PropertyRegistrationConflict(ValueError):
    """An existing address cannot be reused without changing or guessing a link."""


class CustomerRepository:
    PROPERTY_COLUMNS = (
        CustomerProperty.id.label("customer_property_id"), Property.street_address,
        Property.suburb, Property.region, Property.postcode, Property.country_code,
    )

    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def _properties(customer_id: UUID):
        return (
            select(*CustomerRepository.PROPERTY_COLUMNS)
            .join_from(CustomerProperty, Property, CustomerProperty.property_id == Property.id)
            .where(CustomerProperty.customer_id == customer_id)
        )

    @classmethod
    def ticket_properties(cls, customer_id: UUID):
        """Scope Tickets to the exact customer link, even at a shared address."""
        return cls._properties(customer_id).join_from(
            CustomerProperty, Ticket, Ticket.customer_property_id == CustomerProperty.id,
        )

    def history_page(self, query, *, limit: int, offset: int):
        """Fetch one extra row to detect an older page without a separate count."""
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Invalid history page")
        rows = self._session.execute(query.offset(offset).limit(limit + 1)).all()
        return rows[:limit], offset + limit if len(rows) > limit else None

    def get_property(self, customer_id: UUID, customer_property_id: UUID, *, for_update: bool = False) -> PropertyOption:
        query = self._properties(customer_id).where(CustomerProperty.id == customer_property_id)
        if for_update:
            query = query.with_for_update(read=True)
        row = self._session.execute(query).one_or_none()
        if row is None:
            raise PermissionError("Customer property access required")
        return PropertyOption.model_validate(row)

    def list_properties(self, customer_id: UUID, *, limit: int, offset: int) -> list[PropertyOption]:
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("Expected a positive limit and non-negative offset")
        rows = self._session.execute(
            self._properties(customer_id)
            .order_by(Property.suburb, Property.street_address, CustomerProperty.id)
            .limit(limit).offset(offset)
        )
        return [PropertyOption.model_validate(row) for row in rows]

    @staticmethod
    def _address_matches(column, value: str):
        # Existing addresses may predate whitespace normalisation on input.
        normalised = func.btrim(func.regexp_replace(column, r"\s+", " ", "g"))
        return func.lower(normalised) == func.lower(value)

    def _matching_property(self, customer_id: UUID, details: PropertyRegistration) -> UUID | None:
        """Match only the customer's own addresses and keep the link stable through selection."""
        matches = self._session.execute(
            select(CustomerProperty.id, CustomerProperty.role)
            .join_from(CustomerProperty, Property, CustomerProperty.property_id == Property.id)
            .where(
                CustomerProperty.customer_id == customer_id,
                Property.country_code == details.country_code,
                Property.postcode == details.postcode,
                self._address_matches(Property.street_address, details.street_address),
                self._address_matches(Property.suburb, details.suburb),
                self._address_matches(Property.region, details.region),
            )
            .limit(2).with_for_update(of=CustomerProperty)
        ).all()
        if not matches:
            return None
        if len(matches) > 1 or matches[0].role.casefold() != details.role.casefold():
            raise PropertyRegistrationConflict("Review the saved property before continuing")
        return matches[0].id

    def register_property(self, customer_id: UUID, details: PropertyRegistration) -> UUID:
        """Create or reuse a customer property link in the caller's transaction."""
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")
        details = PropertyRegistration.model_validate(details)
        # Two conversations can register the same address before a property row exists.
        customer = self._session.scalar(select(Customer.id).where(Customer.id == customer_id).with_for_update())
        if customer is None:
            raise PermissionError("Customer sign-in required")
        existing = self._matching_property(customer_id, details)
        if existing is not None:
            return existing

        property_id = self._session.scalar(
            insert(Property).values(
                street_address=details.street_address, suburb=details.suburb, region=details.region,
                postcode=details.postcode, country_code=details.country_code,
            ).returning(Property.id)
        )
        return self._session.scalar(
            insert(CustomerProperty).values(
                customer_id=customer_id, property_id=property_id, role=details.role,
            ).returning(CustomerProperty.id)
        )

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
