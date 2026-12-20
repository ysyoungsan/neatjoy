
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend_core.schemas.state import StateData

from executors.step_executor import MISSING_INPUT
from services.input_resolvers import TicketInputResolver
from schemas import StepExecutionContext

from dataclasses import replace

from services.input_resolvers import (
    ContextInputResolver,
    JobContextBundle,
)


@pytest.fixture
def context():
    job_id = uuid4()

    state_data = StateData.model_validate({
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "open",
        },
        "jobs": [
            {
                "id": str(job_id),
                "workflow_id": str(uuid4()),
                "status": "running",
                "steps": [
                    {
                        "key": "validate_request",
                        "status": "idle",
                    }
                ],
            }
        ],
        "outputs": {},
    })

    return StepExecutionContext(
        state_data=state_data,
        state_version=1,
        job_id=job_id,
        job_attempt_id=uuid4(),
        lease_token=uuid4(),
    )


# Test 1: Resolve booking request

def test_resolve_booking_request(context):
    request = {
        "bathrooms": 2,
        "service": "regular",
    }

    ticket = SimpleNamespace(
        request_json=request
    )

    loader = Mock(return_value=ticket)

    resolver = TicketInputResolver(
        load_ticket=loader
    )

    result = resolver(
        "booking_request",
        context,
    )

    assert result == request
    assert result is not request

    loader.assert_called_once_with(
        context.state_data.ticket.id
    )


# Test 2: Empty request

def test_empty_booking_request(context):
    resolver = TicketInputResolver(
        load_ticket=Mock(
            return_value=SimpleNamespace(
                request_json={}
            )
        )
    )

    assert resolver(
        "booking_request",
        context,
    ) == {}


# Test 3: Missing request

def test_missing_booking_request(context):
    resolver = TicketInputResolver(
        load_ticket=Mock(
            return_value=SimpleNamespace(
                request_json=None
            )
        )
    )

    assert resolver(
        "booking_request",
        context,
    ) is MISSING_INPUT


# Test 4: Ticket not found

def test_ticket_not_found(context):
    resolver = TicketInputResolver(
        load_ticket=Mock(return_value=None)
    )

    with pytest.raises(
        LookupError,
        match="Ticket not found",
    ):
        resolver("booking_request", context)


# Test 5: Unsupported input key

def test_unsupported_ticket_input(context):
    loader = Mock()

    resolver = TicketInputResolver(
        load_ticket=loader
    )

    with pytest.raises(
        ValueError,
        match="Unsupported ticket input key",
    ):
        resolver("unknown_input", context)

    loader.assert_not_called()


# Test 6: Invalid request data

def test_invalid_request_json(context):
    resolver = TicketInputResolver(
        load_ticket=Mock(
            return_value=SimpleNamespace(
                request_json="invalid"
            )
        )
    )

    with pytest.raises(
        TypeError,
        match="must be a dictionary",
    ):
        resolver("booking_request", context)


# Test 7: Repository error

def test_ticket_repository_error(context):
    resolver = TicketInputResolver(
        load_ticket=Mock(
            side_effect=RuntimeError(
                "Database connection failed"
            )
        )
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        resolver("booking_request", context)



# ContextInputResolver fixtures

@pytest.fixture
def context_with_job_context(context):
    data = context.model_dump(mode="json")

    data["state_data"]["jobs"][0][
        "job_context_id"
    ] = str(uuid4())

    return StepExecutionContext.model_validate(data)


@pytest.fixture
def context_bundle(context_with_job_context):
    return JobContextBundle(
        id=context_with_job_context.job.job_context_id,
        job_id=context_with_job_context.job_id,
        items=(
            SimpleNamespace(
                key="service_rules",
                content_json={
                    "service_areas": [
                        "Box Hill",
                        "Nelson",
                        "Gables",
                    ]
                },
            ),
            SimpleNamespace(
                key="pricing_rules",
                content_json={
                    "price_per_bathroom": 75,
                },
            ),
        ),
    )


# Test 8: Resolve context input

def test_resolve_context_input(
    context_with_job_context,
    context_bundle,
):
    loader = Mock(return_value=context_bundle)

    resolver = ContextInputResolver(
        load_job_context=loader,
    )

    result = resolver(
        "pricing_rules",
        context_with_job_context,
    )

    assert result == {
        "price_per_bathroom": 75,
    }

    assert result is not (
        context_bundle.items[1].content_json
    )

    loader.assert_called_once_with(
        context_with_job_context.job.job_context_id
    )


# Test 9: No selected JobContext

def test_no_job_context(context):
    loader = Mock()

    resolver = ContextInputResolver(
        load_job_context=loader,
    )

    result = resolver(
        "pricing_rules",
        context,
    )

    assert result is MISSING_INPUT

    loader.assert_not_called()


# Test 10: Missing context input

def test_missing_context_input(
    context_with_job_context,
    context_bundle,
):
    resolver = ContextInputResolver(
        load_job_context=Mock(
            return_value=context_bundle
        ),
    )

    result = resolver(
        "unknown_rules",
        context_with_job_context,
    )

    assert result is MISSING_INPUT


# Test 11: JobContext not found

def test_job_context_not_found(
    context_with_job_context,
):
    resolver = ContextInputResolver(
        load_job_context=Mock(return_value=None),
    )

    with pytest.raises(
        LookupError,
        match="JobContext not found",
    ):
        resolver(
            "pricing_rules",
            context_with_job_context,
        )


# Test 12: Invalid JobContext ownership

@pytest.mark.parametrize(
    "field, error",
    [
        (
            "id",
            "JobContext ID mismatch",
        ),
        (
            "job_id",
            "JobContext belongs to another Job",
        ),
    ],
)
def test_invalid_context_ownership(
    context_with_job_context,
    context_bundle,
    field,
    error,
):
    invalid_bundle = replace(
        context_bundle,
        **{field: uuid4()},
    )

    resolver = ContextInputResolver(
        load_job_context=Mock(
            return_value=invalid_bundle
        ),
    )

    with pytest.raises(ValueError, match=error):
        resolver(
            "pricing_rules",
            context_with_job_context,
        )


# Test 13: Duplicate context keys

def test_duplicate_context_key(
    context_with_job_context,
    context_bundle,
):
    duplicate_bundle = replace(
        context_bundle,
        items=context_bundle.items + (
            SimpleNamespace(
                key="pricing_rules",
                content_json={
                    "price_per_bathroom": 100,
                },
            ),
        ),
    )

    resolver = ContextInputResolver(
        load_job_context=Mock(
            return_value=duplicate_bundle
        ),
    )

    with pytest.raises(
        ValueError,
        match="Duplicate context input key",
    ):
        resolver(
            "pricing_rules",
            context_with_job_context,
        )


# Test 14: Explicit null context value

def test_null_context_value(
    context_with_job_context,
    context_bundle,
):
    null_bundle = replace(
        context_bundle,
        items=(
            SimpleNamespace(
                key="pricing_rules",
                content_json=None,
            ),
        ),
    )

    resolver = ContextInputResolver(
        load_job_context=Mock(
            return_value=null_bundle
        ),
    )

    result = resolver(
        "pricing_rules",
        context_with_job_context,
    )

    assert result is None
    assert result is not MISSING_INPUT


# Test 15: Repository error

def test_context_repository_error(
    context_with_job_context,
):
    resolver = ContextInputResolver(
        load_job_context=Mock(
            side_effect=RuntimeError(
                "Database connection failed"
            )
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        resolver(
            "pricing_rules",
            context_with_job_context,
        )



# Test 16: ContextItem version pinning

def test_context_version_pinning(context_with_job_context):
    old_context = context_with_job_context

    # Create a new Job with a different JobContext.
    data = old_context.model_dump(mode="json")

    new_job_id = str(uuid4())
    new_job_context_id = str(uuid4())

    data["job_id"] = new_job_id
    data["job_attempt_id"] = str(uuid4())
    data["lease_token"] = str(uuid4())

    data["state_data"]["jobs"][0].update(
        id=new_job_id,
        job_context_id=new_job_context_id,
    )

    new_context = StepExecutionContext.model_validate(data)

    # Previously selected ContextItem version.
    old_item = SimpleNamespace(
        id=uuid4(),
        key="pricing_rules",
        version=1,
        is_active=False,
        content_json={
            "price_per_bathroom": 75,
        },
    )

    # Newly published ContextItem version.
    new_item = SimpleNamespace(
        id=uuid4(),
        key="pricing_rules",
        version=2,
        is_active=True,
        content_json={
            "price_per_bathroom": 85,
        },
    )

    old_bundle = JobContextBundle(
        id=old_context.job.job_context_id,
        job_id=old_context.job_id,
        items=(old_item,),
    )

    new_bundle = JobContextBundle(
        id=new_context.job.job_context_id,
        job_id=new_context.job_id,
        items=(new_item,),
    )

    bundles = {
        old_bundle.id: old_bundle,
        new_bundle.id: new_bundle,
    }

    loader = Mock(side_effect=bundles.get)

    resolver = ContextInputResolver(
        load_job_context=loader,
    )

    # Existing Job uses version 1.
    assert resolver("pricing_rules", old_context) == {
        "price_per_bathroom": 75,
    }

    # New Job uses version 2.
    assert resolver("pricing_rules", new_context) == {
        "price_per_bathroom": 85,
    }

    # Simulate resuming the existing Job in a new JobAttempt.
    resume_data = old_context.model_dump(mode="json")

    resume_data["job_attempt_id"] = str(uuid4())
    resume_data["lease_token"] = str(uuid4())

    resumed_context = StepExecutionContext.model_validate(
        resume_data
    )

    # Resumed Job must still use version 1.
    assert resolver("pricing_rules", resumed_context) == {
        "price_per_bathroom": 75,
    }

    # Verify that the originally selected JobContext IDs are used.
    assert [
        call.args[0]
        for call in loader.call_args_list
    ] == [
        old_bundle.id,
        new_bundle.id,
        old_bundle.id,
    ]

