"""Versioned ContextItems. The caller owns the transaction and commit."""

from collections.abc import Collection, Mapping
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend_core.db.models import ContextItem, Job, JobContext, Ticket
from backend_core.schemas.booking_rules import BOOKING_RULE_KEYS, BookingConfiguration, BookingRules


class ContextItemRepository:
    def __init__(self, session: Session):
        self._session = session

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    def create_draft(self, *, key: str, version: int, content_json: dict, kind: str = "rule") -> UUID:
        """Retrying the same revision preserves its ID, content and activation status."""
        self._require_transaction()
        if type(version) is not int or version < 1 or not key.strip() or not kind.strip():
            raise ValueError("Expected a key, kind and positive ContextItem version")
        if not isinstance(content_json, dict):
            raise ValueError("ContextItem content must be a JSON object")

        item_id = self._session.scalar(
            insert(ContextItem)
            .values(key=key, version=version, kind=kind, content_json=content_json, is_active=False)
            .on_conflict_do_nothing(index_elements=[ContextItem.key, ContextItem.version])
            .returning(ContextItem.id)
        )
        if item_id is None:
            item_id = self._session.scalar(select(ContextItem.id).where(
                ContextItem.key == key, ContextItem.version == version,
                ContextItem.kind == kind, ContextItem.content_json == content_json,
            ))
            if item_id is None:
                raise ValueError(f"Conflicting ContextItem revision {key} v{version}")
        return item_id

    def get_active(self, keys: Collection[str], *, for_update: bool = False) -> dict[str, ContextItem]:
        """Read the requested keys in one snapshot. Omit absent keys and reject ambiguity."""
        query = select(ContextItem).where(ContextItem.key.in_(keys), ContextItem.is_active)
        if for_update:
            # Match the lock order used by JobContextRepository during a claim.
            query = query.order_by(ContextItem.id).with_for_update()
        items = {}
        for item in self._session.scalars(query.execution_options(populate_existing=True)):
            if item.key in items:
                raise ValueError(f"Multiple active revisions of {item.key}")
            items[item.key] = item
        return items

    def get_by_ids(self, item_ids: Mapping[str, UUID]) -> dict[str, ContextItem]:
        """Resolve exact references, including revisions retired after a Job was pinned."""
        if any(not isinstance(item_id, UUID) for item_id in item_ids.values()):
            raise ValueError("ContextItem IDs must be UUIDs")
        items = self._session.scalars(
            select(ContextItem).where(ContextItem.id.in_(item_ids.values())).execution_options(populate_existing=True)
        )
        selected = {item.key: item for item in items}
        if {key: item.id for key, item in selected.items()} != item_ids:
            raise LookupError("Missing or mismatched ContextItem reference")
        return selected

    @staticmethod
    def _configuration(items: dict[str, ContextItem]) -> BookingConfiguration:
        if items.keys() != BOOKING_RULE_KEYS:
            raise LookupError("Expected exactly the three booking rule revisions")
        if any(item.kind != "rule" for item in items.values()):
            raise ValueError("Booking configuration requires rule ContextItems")
        return BookingConfiguration(
            rules=BookingRules.model_validate({key: item.content_json for key, item in items.items()}),
            item_ids={key: item.id for key, item in items.items()},
        )

    def get_booking_rules(self, item_ids: Mapping[str, UUID] | None = None) -> BookingConfiguration:
        """Load either the active combination or a complete set of trusted references."""
        items = self.get_active(BOOKING_RULE_KEYS) if item_ids is None else self.get_by_ids(item_ids)
        return self._configuration(items)

    def publish_booking_rules(self, changes: Mapping[str, UUID]) -> BookingConfiguration:
        """Validate the proposed combination before switching any active revisions."""
        self._require_transaction()
        if not changes or not BOOKING_RULE_KEYS.issuperset(changes):
            raise ValueError("Select one or more booking rule revisions")

        active = self._lock_booking_rules()
        return self._activate(active, changes)

    def publish_booking_content(self, rules: BookingRules) -> dict[str, int]:
        """Allocate revisions only for changed files, preserving existing drafts and pinned IDs."""
        self._require_transaction()
        active = self._lock_booking_rules()
        versions = {key: item.version for key, item in active.items()}
        changed = {
            key: content for key, content in rules.model_dump(mode="json").items()
            if key not in active or active[key].kind != "rule" or active[key].content_json != content
        }
        if not changed:
            return versions

        previous = active.get("service_rules")
        if previous is not None and "schema_version" not in previous.content_json:
            self._check_legacy_bookings()

        latest = self._session.execute(
            select(ContextItem.key, func.max(ContextItem.version).label("version"))
            .where(ContextItem.key.in_(changed)).group_by(ContextItem.key)
        )
        next_versions = {row.key: row.version + 1 for row in latest}
        drafts = {}
        for key, content in changed.items():
            versions[key] = next_versions.get(key, 1)
            drafts[key] = self.create_draft(key=key, version=versions[key], content_json=content)
        self._activate(active, drafts)
        return versions

    def _check_legacy_bookings(self) -> None:
        """Legacy bookings select active rules on first claim, not at confirmation."""
        pending = self._session.scalar(
            select(Ticket.id)
            .outerjoin(Job, Job.ticket_id == Ticket.id)
            .outerjoin(JobContext, JobContext.job_id == Job.id)
            .where(Ticket.request_json["condition_flags"].is_not(None), JobContext.id.is_(None))
            .limit(1)
        )
        if pending is not None:
            raise ValueError("Allow legacy booking Jobs to pin their rules before publication")

    def _lock_booking_rules(self) -> dict[str, ContextItem]:
        # The first publication has no active rows to lock. Serialize publishers
        # before reading the remaining active revisions, including on first use.
        self._session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('neatjoy.booking_rules', 0))"))
        return self.get_active(BOOKING_RULE_KEYS, for_update=True)

    def _activate(self, active: dict[str, ContextItem], changes: Mapping[str, UUID]) -> BookingConfiguration:
        proposed = self.get_by_ids(changes)
        for key, item in proposed.items():
            if key in active and item.version < active[key].version:
                raise ValueError(f"Stale ContextItem revision for {key}")

        configuration = self._configuration(active | proposed)
        for key, item in proposed.items():
            if item.is_active:
                continue
            if key in active:
                active[key].is_active = False
            item.is_active = True
        self._session.flush()
        return configuration
