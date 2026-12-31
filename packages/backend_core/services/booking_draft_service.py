"""Prepare booking changes in memory and save a validated batch in the caller's transaction."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.db.models import Conversation
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.conversation import ConversationRepository
from backend_core.repositories.customer import CustomerRepository
from backend_core.schemas.assessment import BookingAssessment
from backend_core.schemas.booking import BookingDraft
from backend_core.schemas.booking_draft import BookingDraftChange, BookingDraftUpdate, BookingProgress
from backend_core.schemas.booking_rules import BookingConfiguration, BookingRules
from backend_core.schemas.conversation import PropertyRegistrationResult, PropertySelection
from backend_core.schemas.property import PropertyRegistration
from backend_core.schemas.rules import MISSING


class BookingDraftEditor:
    """One rules snapshot, with no session or writes during a conversation turn."""

    def __init__(self, rules: BookingRules):
        self._rules = rules

    def _apply(self, draft: BookingDraft, changes: list[BookingDraftChange]) -> BookingDraft:
        data = draft.model_dump(mode="json")
        answers = []
        fields = set()
        for change in changes:
            if change.scope == "draft":
                fields.add(change.key)
                self._edit_field(data, change)
            else:
                answers.append(change)

        if "service" in data and data["service"] != draft.service:
            self._change_service(data, keep_frequency="frequency" in fields)
        if answers:
            if "service" not in data:
                raise ValueError("Select a service before answering assessment questions")
            self._edit_assessment(data, answers)
        return BookingDraft.model_validate(data)

    def _change_service(self, data: dict, *, keep_frequency: bool) -> None:
        """Keep compatible answers. Apply explicit new answers after switching profiles."""
        service = self._rules.service_rules.get_service(data["service"])
        if service is None:
            raise ValueError("Unsupported service")
        if not keep_frequency and data.get("frequency") not in service.frequencies:
            data.pop("frequency", None)
        if "assessment" not in data:
            return
        factors = self._rules.assessment_rules.factors_for(service.assessment_profile)
        assessment = data["assessment"]
        assessment["booking"] = {k: v for k, v in assessment["booking"].items() if k in factors}
        for room in assessment["bathrooms"]:
            room["answers"] = {k: v for k, v in room["answers"].items() if k in factors}

    @staticmethod
    def _edit_field(fields: dict, change: BookingDraftChange) -> None:
        if change.operation == "set":
            fields[change.key] = change.value
        else:
            if change.scope != "draft" and change.key not in fields:
                raise ValueError("No matching assessment answer to clear")
            fields.pop(change.key, None)

    def _edit_assessment(self, data: dict, changes: list[BookingDraftChange]) -> None:
        assessment = data.setdefault("assessment", {"booking": {}, "bathrooms": []})
        rooms = assessment["bathrooms"]
        removed = []
        for change in changes:
            if change.scope == "booking":
                self._edit_field(assessment["booking"], change)
                continue

            index = change.bathroom_index
            if index > len(rooms) or (index == len(rooms) and change.operation == "clear"):
                raise ValueError("Unknown bathroom index")
            if change.key is MISSING:
                if change.operation == "clear":
                    removed.append(index)
                elif index == len(rooms):
                    rooms.append(change.value.model_dump(mode="json"))
                else:
                    raise ValueError("Edit individual answers on an existing bathroom")
            else:
                if index == len(rooms):
                    rooms.append({"answers": {}})
                self._edit_field(rooms[index]["answers"], change)

        # All indices refer to the same batch, even when a room is removed.
        for index in sorted(removed, reverse=True):
            rooms.pop(index)
        if not rooms and not assessment["booking"]:
            data.pop("assessment")

    @staticmethod
    def _check_answers(changes: list[BookingDraftChange], assessment: BookingAssessment) -> None:
        """Drop obsolete saved answers, but reject new answers to inapplicable questions."""
        removed = [c.bathroom_index for c in changes if c.key is MISSING and c.operation == "clear"]
        for change in changes:
            if change.operation == "clear" or change.scope == "draft":
                continue
            answers = assessment.booking
            if change.scope == "bathroom":
                index = change.bathroom_index - sum(i < change.bathroom_index for i in removed)
                answers = assessment.bathrooms[index].answers
            keys = change.value.answers if change.key is MISSING else [change.key]
            if any(key not in answers for key in keys):
                raise ValueError("Answer does not apply to the current assessment")

    def evaluate(
        self, draft: BookingDraft, *, booking_revision: int, changes: list[BookingDraftChange] | None = None,
        location: tuple[str, str] | None = None,
    ) -> BookingProgress:
        """Only an authenticated customer's verified property supplies the location."""
        if changes:
            draft = self._apply(draft, changes)
        result = draft.assess(self._rules)
        if result is not None and draft.assessment is not MISSING:
            if changes:
                self._check_answers(changes, result.assessment)
            draft = draft.model_copy(update={"assessment": result.assessment})
        missing = [key for key in ("service", "frequency") if getattr(draft, key) is MISSING]
        assessment_complete = result is not None and result.complete
        complete = assessment_complete and not missing
        ready = complete and location is not None and self._eligible(draft, location)
        requested = 0 if draft.bathroom_count is MISSING else draft.bathroom_count
        supplied = 0 if draft.assessment is MISSING else len(draft.assessment.bathrooms)
        return BookingProgress(
            draft=draft, booking_revision=booking_revision, missing_fields=missing,
            missing_bathrooms=result.missing_bathrooms if result else max(0, requested - supplied),
            questions=result.unanswered_questions if result else [],
            assessment_complete=assessment_complete, draft_complete=complete, ready_for_confirmation=ready,
        )

    def _eligible(self, draft: BookingDraft, location: tuple[str, str]) -> bool:
        country_code, postcode = location
        outcome = self._rules.service_rules.assess_eligibility(
            service=draft.service, frequency=draft.frequency, bathroom_count=len(draft.assessment.bathrooms),
            country_code=country_code, postcode=postcode,
        )
        # The Worker can route a complete request to the owner.
        return outcome != "unsupported_service"


@dataclass(frozen=True)
class BookingContext:
    """One detached rules snapshot and the verified property's country and postcode, if selected."""

    configuration: BookingConfiguration
    location: tuple[str, str] | None

    def evaluate(
        self, draft: BookingDraft, revision: int, changes: list[BookingDraftChange] | None = None,
    ) -> BookingProgress:
        return BookingDraftEditor(self.configuration.rules).evaluate(
            draft, booking_revision=revision, changes=changes, location=self.location,
        )


class BookingDraftService:
    def __init__(
        self, session: Session, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ):
        self._session = session
        self._conversations = ConversationRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)

    def get_progress(self, conversation_id: UUID) -> BookingProgress:
        return self._evaluate(self._conversations.get_booking(conversation_id))

    def get_context(self, conversation_id: UUID, *, expected_revision: int) -> BookingContext:
        conversation = self._conversations.get_booking(conversation_id, expected_revision=expected_revision)
        return self._context(conversation)

    def _customer_booking(self, conversation_id: UUID, expected_revision: int) -> Conversation:
        if expected_revision is None:
            raise ValueError("Booking revision is required")
        conversation = self._conversations.get_booking(conversation_id, expected_revision=expected_revision)
        if conversation.customer_id is None:
            raise PermissionError("Customer sign-in required")
        return conversation

    def _apply_selection(self, conversation: Conversation, customer_property_id: UUID) -> None:
        """Only a switch between two addresses invalidates previously supplied details."""
        draft = conversation.booking_draft
        if conversation.selected_customer_property_id is not None and draft:
            draft = BookingDraft.model_validate(draft).model_dump(
                mode="json", include={"service", "frequency", "preferred_date", "preferred_time"},
            ) or None
        self._conversations.replace_booking(conversation, draft=draft, customer_property_id=customer_property_id)
        self._session.flush()

    def register_property(
        self, conversation_id: UUID, *, details: PropertyRegistration, expected_revision: int,
    ) -> PropertyRegistrationResult:
        """Save the address and fill an empty selection in the same transaction."""
        conversation = self._customer_booking(conversation_id, expected_revision)
        link_id = CustomerRepository(self._session).register_property(conversation.customer_id, details)
        if conversation.selected_customer_property_id is None:
            self._apply_selection(conversation, link_id)
        return PropertyRegistrationResult(
            customer_property_id=link_id, selected_customer_property_id=conversation.selected_customer_property_id,
            booking_revision=conversation.booking_revision,
        )

    def select_property(
        self, conversation_id: UUID, *, customer_property_id: UUID, expected_revision: int,
    ) -> PropertySelection:
        """Select a saved property without carrying answers from another address."""
        if not isinstance(customer_property_id, UUID):
            raise ValueError("A customer property ID is required")
        conversation = self._customer_booking(conversation_id, expected_revision)
        if conversation.selected_customer_property_id != customer_property_id:
            CustomerRepository(self._session).lock_customer_property(conversation.customer_id, customer_property_id)
            self._apply_selection(conversation, customer_property_id)
        return PropertySelection(
            selected_customer_property_id=conversation.selected_customer_property_id,
            booking_revision=conversation.booking_revision,
        )

    def update(self, conversation_id: UUID, update: BookingDraftUpdate) -> BookingProgress:
        update = BookingDraftUpdate.model_validate(update)
        conversation = self._conversations.get_booking(conversation_id, expected_revision=update.booking_revision)
        progress = self._evaluate(conversation, update)
        self._conversations.replace_booking(
            conversation, draft=progress.draft.model_dump(mode="json") or None,
            customer_property_id=conversation.selected_customer_property_id,
        )
        self._session.flush()
        progress.booking_revision = conversation.booking_revision
        return progress

    def _evaluate(self, conversation: Conversation, update: BookingDraftUpdate | None = None) -> BookingProgress:
        draft = BookingDraft.model_validate(conversation.booking_draft or {})
        return self._context(conversation).evaluate(
            draft, conversation.booking_revision, update.changes if update else None,
        )

    def _context(self, conversation: Conversation) -> BookingContext:
        configuration = ContextItemRepository(self._session).get_booking_rules()
        location = None
        if conversation.selected_customer_property_id is not None:
            location = CustomerRepository(self._session).property_location(
                conversation.customer_id, conversation.selected_customer_property_id,
            )
        return BookingContext(configuration, location)
