"""Booking publication with the application role on isolated PostgreSQL."""

import os
from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from backend_core.db.models import ContextItem
from backend_core.repositories.context_item import ContextItemRepository

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue
from .test_step_run_concurrency import _assert_lock_not_available, _configure_transaction


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Real booking keys and committed revisions require isolated PostgreSQL",
)


def _drafts(repository, data, version=1):
    return {
        key: repository.create_draft(key=key, version=version, content_json=content)
        for key, content in data.items()
    }


def test_writes_require_a_caller_transaction(db_session):
    repository = ContextItemRepository(db_session)
    with pytest.raises(RuntimeError, match="transaction"):
        repository.create_draft(key="service_rules", version=1, content_json={})
    with pytest.raises(RuntimeError, match="transaction"):
        repository.publish_booking_rules({"service_rules": uuid4()})


def test_retry_preserves_revisions_and_rejects_conflicting_content(db_session, booking_configuration):
    repo = ContextItemRepository(db_session)
    with db_session.begin():
        drafts = _drafts(repo, booking_configuration)
        assert repo.get_active(drafts.keys()) == {}
        with pytest.raises(LookupError):
            repo.get_booking_rules()
        initial = repo.publish_booking_rules(drafts)
        assert initial.rules.model_dump(mode="json") == booking_configuration
        assert _drafts(repo, booking_configuration) == drafts
        assert repo.publish_booking_rules(drafts) == initial
        with pytest.raises(ValueError, match="Conflicting"):
            repo.create_draft(key="service_rules", version=1, content_json={"other": True})
        with pytest.raises(ValueError, match="Conflicting"):
            repo.create_draft(key="service_rules", version=1, kind="policy",
                              content_json=booking_configuration["service_rules"])
        assert repo.get_booking_rules() == initial
        assert set(db_session.scalars(select(ContextItem.id))) == set(drafts.values())


def test_related_changes_are_validated_and_activated_together(db_session, booking_configuration):
    repo = ContextItemRepository(db_session)
    with db_session.begin():
        initial = repo.publish_booking_rules(_drafts(repo, booking_configuration))
        revised = deepcopy(booking_configuration)
        revised["service_rules"]["services"][0]["pricing_plan"] = "new_plan"
        revised["pricing_rules"]["plans"][0]["key"] = "new_plan"
        changes = _drafts(repo, {key: revised[key] for key in ("service_rules", "pricing_rules")}, 2)
        for key, item_id in changes.items():
            with pytest.raises(ValidationError, match="Unknown pricing plan"):
                repo.publish_booking_rules({key: item_id})
            assert repo.get_booking_rules() == initial

        published = repo.publish_booking_rules(changes)
        assert published.item_ids == initial.item_ids | changes
        assert published.rules.model_dump(mode="json") == revised
        assert repo.get_booking_rules(initial.item_ids) == initial
        with pytest.raises(ValueError, match="Stale"):
            repo.publish_booking_rules(initial.item_ids)
        assert repo.get_booking_rules() == published


def test_rejects_incomplete_unknown_mismatched_and_invalid_references(db_session, booking_configuration):
    repo = ContextItemRepository(db_session)
    with db_session.begin():
        drafts = _drafts(repo, booking_configuration)
        with pytest.raises(ValueError):
            repo.publish_booking_rules({})
        with pytest.raises(ValueError):
            repo.publish_booking_rules({"other": uuid4()})
        with pytest.raises(LookupError):
            repo.publish_booking_rules({"pricing_rules": drafts["pricing_rules"]})
        for wrong in (uuid4(), drafts["assessment_rules"]):
            with pytest.raises(LookupError):
                repo.publish_booking_rules(drafts | {"pricing_rules": wrong})
        with pytest.raises(ValueError, match="UUID"):
            repo.publish_booking_rules({"pricing_rules": None})
        wrong_kind = repo.create_draft(key="pricing_rules", kind="policy", version=2,
                                       content_json=booking_configuration["pricing_rules"])
        with pytest.raises(ValueError, match="rule"):
            repo.publish_booking_rules(drafts | {"pricing_rules": wrong_kind})
        invalid = repo.create_draft(key="service_rules", version=2, content_json={"unexpected": True})
        with pytest.raises(ValidationError):
            repo.publish_booking_rules(drafts | {"service_rules": invalid})
        assert repo.get_active(drafts.keys()) == {}
        repo.publish_booking_rules(drafts)
        with pytest.raises(LookupError):
            repo.get_booking_rules({"pricing_rules": drafts["pricing_rules"]})


def test_ambiguous_active_rules_fail_closed(db_session, booking_configuration):
    repo = ContextItemRepository(db_session)
    with db_session.begin():
        drafts = _drafts(repo, booking_configuration)
        repo.publish_booking_rules(drafts)
        db_session.add(ContextItem(key="service_rules", version=2, kind="rule", is_active=True,
                                   content_json=booking_configuration["service_rules"]))
        with pytest.raises(ValueError, match="Multiple active"):
            repo.get_booking_rules()
        with pytest.raises(ValueError, match="Multiple active"):
            repo.publish_booking_rules(drafts)


def test_concurrent_publication_and_rollback(fresh_postgres_engine, booking_configuration):
    with Session(fresh_postgres_engine) as first, Session(fresh_postgres_engine) as second:
        a, b = ContextItemRepository(first), ContextItemRepository(second)
        with first.begin():
            initial = _drafts(a, booking_configuration)
            revised = _drafts(a, booking_configuration, 2)

        # Even the first publication is exclusive when no previous active row exists.
        with first.begin():
            original = a.publish_booking_rules(initial)
            with second.begin():
                assert b.get_active(initial.keys()) == {}
            with pytest.raises(DBAPIError) as blocked, second.begin():
                _configure_transaction(second)
                b.publish_booking_rules(revised)
            _assert_lock_not_available(blocked.value)

        with pytest.raises(RuntimeError, match="rollback"), second.begin():
            b.publish_booking_rules(revised)
            with first.begin():
                assert a.get_booking_rules() == original
            raise RuntimeError("rollback after activation")
        with second.begin():
            assert b.get_booking_rules() == original
            published = b.publish_booking_rules(revised)
        with first.begin():
            assert a.get_booking_rules() == published
            assert published.item_ids == revised
            assert a.get_booking_rules(initial) == original
