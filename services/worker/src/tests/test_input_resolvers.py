
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend_core.schemas.state import StateData

from executors.step_executor import MISSING_INPUT
from schemas import StepExecutionContext, StepIdentity

from dataclasses import replace

from services.input_resolvers import (
    JobContextBundle,
    TicketInputResolver,
    ContextInputResolver,
    OutputInputResolver, 
    StateInputResolver,
    DatabaseInputResolver,
)


@pytest.fixture
def context():
    job_id = uuid4()

    state_data = StateData.model_validate({
        "ticket": {
            "id": str(uuid4()),
            "type": "booking",
            "status": "in_progress",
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
        identity=StepIdentity(
            state_data.ticket.id, job_id, uuid4(), uuid4(), "validate_request", f"{job_id}:validate_request",
        ),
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

    return StepExecutionContext.model_validate_json(json.dumps(data))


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

    data["identity"]["job_id"] = new_job_id
    data["identity"]["operation_key"] = f"{new_job_id}:validate_request"
    data["identity"]["job_attempt_id"] = str(uuid4())
    data["lease_token"] = str(uuid4())

    data["state_data"]["jobs"][0].update(
        id=new_job_id,
        job_context_id=new_job_context_id,
    )

    new_context = StepExecutionContext.model_validate_json(json.dumps(data))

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

    resume_data["identity"]["job_attempt_id"] = str(uuid4())
    resume_data["lease_token"] = str(uuid4())

    resumed_context = StepExecutionContext.model_validate_json(json.dumps(resume_data))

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



# OutputInputResolver fixture

@pytest.fixture
def output_case(context):
    data = context.model_dump(mode="json")

    output_id = uuid4()

    data["state_data"]["outputs"]["result"] = str(
        output_id
    )

    context = StepExecutionContext.model_validate_json(json.dumps(data))

    output = SimpleNamespace(
        id=output_id,
        job_id=context.job_id,
        key="result",
        type="value",
        value_json={"condition": "regular"},
    )

    loader = Mock(return_value=output)
    reference_resolver = Mock()
    file_resolver = Mock()

    resolver = OutputInputResolver(
        load_job_output=loader,
        resolve_reference=reference_resolver,
        resolve_file=file_resolver,
    )

    return SimpleNamespace(
        context=context,
        output=output,
        loader=loader,
        reference_resolver=reference_resolver,
        file_resolver=file_resolver,
        resolver=resolver,
    )


# Test 17: Resolve value output

@pytest.mark.parametrize(
    "value",
    [
        {"condition": "regular"},
        None,
        False,
        0,
    ],
)
def test_resolve_value_output(output_case, value):
    case = output_case

    case.output.value_json = value

    result = case.resolver("result", case.context)

    assert result == value

    if isinstance(value, dict):
        assert result is not value

    case.loader.assert_called_once_with(
        case.output.id
    )

    case.reference_resolver.assert_not_called()
    case.file_resolver.assert_not_called()


# Test 18: Missing output selection

def test_missing_output_selection(output_case):
    case = output_case

    result = case.resolver(
        "unknown_output",
        case.context,
    )

    assert result is MISSING_INPUT

    case.loader.assert_not_called()


# Test 19: Invalid JobOutput

@pytest.mark.parametrize(
    "invalid_field, error_type, error",
    [
        (
            "missing",
            LookupError,
            "JobOutput not found",
        ),
        (
            "id",
            ValueError,
            "JobOutput ID mismatch",
        ),
        (
            "key",
            ValueError,
            "JobOutput key mismatch",
        ),
        (
            "job_id",
            ValueError,
            "JobOutput does not belong",
        ),
    ],
)
def test_invalid_job_output(
    output_case,
    invalid_field,
    error_type,
    error,
):
    case = output_case

    if invalid_field == "missing":
        case.loader.return_value = None

    elif invalid_field == "key":
        case.output.key = "wrong_key"

    else:
        setattr(
            case.output,
            invalid_field,
            uuid4(),
        )

    with pytest.raises(error_type, match=error):
        case.resolver("result", case.context)


# Test 20: Output from an earlier Job

@pytest.mark.parametrize("outcome", [None, "approved"])
def test_output_from_earlier_job(output_case, outcome):
    case = output_case

    earlier_job_id = uuid4()

    data = case.context.model_dump(mode="json")

    data["state_data"]["jobs"].insert(
        0,
        {
            "id": str(earlier_job_id),
            "workflow_id": str(uuid4()),
            "status": "completed",
            "outcome": outcome,
            "steps": [
                {
                    "key": "previous_step",
                    "status": "completed",
                    "step_run_id": str(uuid4()),
                }
            ],
        },
    )

    context = StepExecutionContext.model_validate_json(json.dumps(data))

    case.output.job_id = earlier_job_id

    result = case.resolver("result", context)

    assert result == case.output.value_json


# Test 21: Resolve reference output

@pytest.mark.parametrize(
    "entity",
    ["Quote", "Approval", "InputRequest"],
)
def test_resolve_reference_output(output_case, entity):
    case = output_case

    record_id = uuid4()

    case.output.type = "reference"

    case.output.value_json = {
        "entity": entity,
        "id": str(record_id),
    }

    record = SimpleNamespace(id=record_id)

    case.reference_resolver.return_value = record

    result = case.resolver(
        "result",
        case.context,
    )

    assert result is record

    case.reference_resolver.assert_called_once_with(
        entity,
        record_id,
        case.context,
    )

    case.file_resolver.assert_not_called()


# Test 22: Invalid reference output

@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        {"entity": "Quote"},
        {"entity": "Quote", "id": "invalid_uuid"},
    ],
)
def test_invalid_reference_output(output_case, value):
    case = output_case

    case.output.type = "reference"
    case.output.value_json = value

    with pytest.raises(
        ValueError,
        match="Invalid reference output",
    ):
        case.resolver("result", case.context)

    case.reference_resolver.assert_not_called()


# Test 23: Referenced record not found

def test_referenced_record_not_found(output_case):
    case = output_case

    case.output.type = "reference"

    case.output.value_json = {
        "entity": "Quote",
        "id": str(uuid4()),
    }

    case.reference_resolver.return_value = None

    with pytest.raises(
        LookupError,
        match="Referenced record not found",
    ):
        case.resolver("result", case.context)


# Test 24: Resolve file output

def test_resolve_file_output(output_case):
    case = output_case

    case.output.type = "file"

    case.output.value_json = {
        "bucket": "quotes",
        "path": "quote.pdf",
    }

    case.file_resolver.return_value = {
        "bucket": "quotes",
        "path": "quote.pdf",
    }

    result = case.resolver(
        "result",
        case.context,
    )

    assert result == case.output.value_json

    case.file_resolver.assert_called_once_with(
        case.output.value_json,
        case.context,
    )

    case.reference_resolver.assert_not_called()


# Test 25: Invalid file output

def test_invalid_file_output(output_case):
    case = output_case

    case.output.type = "file"
    case.output.value_json = {}

    with pytest.raises(
        ValueError,
        match="Invalid file output",
    ):
        case.resolver("result", case.context)

    case.file_resolver.assert_not_called()


# Test 26: Referenced file not found

def test_referenced_file_not_found(output_case):
    case = output_case

    case.output.type = "file"

    case.output.value_json = {
        "bucket": "quotes",
        "path": "quote.pdf",
    }

    case.file_resolver.return_value = None

    with pytest.raises(
        LookupError,
        match="Referenced file not found",
    ):
        case.resolver("result", case.context)


# Test 27: Unsupported output type

def test_unsupported_output_type(output_case):
    case = output_case

    case.output.type = "unknown"

    with pytest.raises(
        ValueError,
        match="Unsupported JobOutput type",
    ):
        case.resolver("result", case.context)


# Test 28: Repository error

def test_output_repository_error(output_case):
    case = output_case

    case.loader.side_effect = RuntimeError(
        "Database connection failed"
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        case.resolver("result", case.context)



# Test 29: Resolve State inputs

@pytest.mark.parametrize(
    "key",
    [
        "ticket_progress",
        "job_progress",
        "output_references",
    ],
)
def test_resolve_state_input(context, key):
    data = context.model_dump(mode="json")

    output_id = str(uuid4())

    data["state_data"]["outputs"]["quote"] = output_id

    context = StepExecutionContext.model_validate_json(json.dumps(data))

    resolver = StateInputResolver()

    expected = {
        "ticket_progress": (
            context.state_data.ticket.model_dump(mode="json")
        ),
        "job_progress": (
            context.job.model_dump(mode="json")
        ),
        "output_references": {
            "quote": output_id,
        },
    }

    result = resolver(key, context)

    assert result == expected[key]


# Test 30: Resolve the current Job

def test_resolve_current_job_progress(context):
    data = context.model_dump(mode="json")

    earlier_job_id = uuid4()

    data["state_data"]["jobs"].insert(
        0,
        {
            "id": str(earlier_job_id),
            "workflow_id": str(uuid4()),
            "status": "completed",
            "steps": [
                {
                    "key": "previous_step",
                    "status": "completed",
                    "step_run_id": str(uuid4()),
                }
            ],
        },
    )

    context = StepExecutionContext.model_validate_json(json.dumps(data))

    resolver = StateInputResolver()

    result = resolver("job_progress", context)

    assert result["id"] == str(context.job_id)

    assert result["id"] != str(earlier_job_id)


# Test 31: Returned data must not modify State

def test_state_input_isolation(context):
    data = context.model_dump(mode="json")

    data["state_data"]["outputs"]["quote"] = str(uuid4())

    context = StepExecutionContext.model_validate_json(json.dumps(data))

    original = context.model_dump(mode="json")

    resolver = StateInputResolver()

    ticket = resolver("ticket_progress", context)
    job = resolver("job_progress", context)
    outputs = resolver("output_references", context)

    # Modify the returned dictionaries.
    ticket["status"] = "closed"
    ticket["closure_reason"] = "declined"
    job["status"] = "completed"
    job["outcome"] = "declined"
    job["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="declined",
    )
    outputs.clear()

    # Original State must remain unchanged.
    assert context.model_dump(mode="json") == original


# Test 32: Empty output references

def test_empty_output_references(context):
    resolver = StateInputResolver()

    result = resolver(
        "output_references",
        context,
    )

    assert result == {}
    assert result is not MISSING_INPUT


# Test 33: Unsupported State input key

def test_unsupported_state_input(context):
    resolver = StateInputResolver()

    with pytest.raises(
        ValueError,
        match="Unsupported state input key",
    ):
        resolver("unknown_input", context)



# DatabaseInputResolver fixture

@pytest.fixture
def database_case(context):
    customer = SimpleNamespace(
        id=uuid4(),
        name="Alex",
    )

    property_record = SimpleNamespace(
        id=uuid4(),
        suburb="Box Hill",
    )

    customer_property = SimpleNamespace(
        id=uuid4(),
        customer_id=customer.id,
        property_id=property_record.id,
    )

    ticket = SimpleNamespace(
        id=context.state_data.ticket.id,
        customer_property_id=customer_property.id,
    )

    records = {
        "ticket": ticket,
        "customer_property": customer_property,
        "customer": customer,
        "property": property_record,
    }

    loaders = {
        key: Mock(return_value=record)
        for key, record in records.items()
    }

    resolver = DatabaseInputResolver(
        load_ticket=loaders["ticket"],
        load_customer_property=loaders["customer_property"],
        load_customer=loaders["customer"],
        load_property=loaders["property"],
    )

    return SimpleNamespace(
        context=context,
        records=records,
        loaders=loaders,
        resolver=resolver,
    )


# Test 34: Resolve database inputs

@pytest.mark.parametrize(
    "key",
    ["customer", "property"],
)
def test_resolve_database_input(database_case, key):
    case = database_case

    result = case.resolver(
        key,
        case.context,
    )

    assert result is case.records[key]

    case.loaders["ticket"].assert_called_once_with(
        case.context.state_data.ticket.id
    )

    case.loaders["customer_property"].assert_called_once_with(
        case.records["ticket"].customer_property_id
    )

    case.loaders[key].assert_called_once_with(
        case.records[key].id
    )

    other_key = (
        "property" if key == "customer" else "customer"
    )

    case.loaders[other_key].assert_not_called()


# Test 35: Guest Ticket without CustomerProperty

@pytest.mark.parametrize(
    "key",
    ["customer", "property"],
)
def test_guest_ticket_database_input(database_case, key):
    case = database_case

    case.records["ticket"].customer_property_id = None

    result = case.resolver(
        key,
        case.context,
    )

    assert result is MISSING_INPUT

    case.loaders["customer_property"].assert_not_called()
    case.loaders["customer"].assert_not_called()
    case.loaders["property"].assert_not_called()


# Test 36: Missing or mismatched database records

@pytest.mark.parametrize(
    "loader_key, input_key, entity",
    [
        ("ticket", "customer", "Ticket"),
        (
            "customer_property",
            "customer",
            "CustomerProperty",
        ),
        ("customer", "customer", "Customer"),
        ("property", "property", "Property"),
    ],
)
@pytest.mark.parametrize(
    "problem",
    ["missing", "id_mismatch"],
)
def test_invalid_database_record(
    database_case,
    loader_key,
    input_key,
    entity,
    problem,
):
    case = database_case

    if problem == "missing":
        case.loaders[loader_key].return_value = None

        error_type = LookupError
        error = f"{entity} not found"

    else:
        case.records[loader_key].id = uuid4()

        error_type = ValueError
        error = f"{entity} ID mismatch"

    with pytest.raises(error_type, match=error):
        case.resolver(
            input_key,
            case.context,
        )


# Test 37: Unsupported database input key

def test_unsupported_database_input(database_case):
    case = database_case

    with pytest.raises(
        ValueError,
        match="Unsupported database input key",
    ):
        case.resolver(
            "unknown_entity",
            case.context,
        )

    for loader in case.loaders.values():
        loader.assert_not_called()


# Test 38: Repository execution error

def test_database_repository_error(database_case):
    case = database_case

    case.loaders["customer_property"].side_effect = (
        RuntimeError("Database connection failed")
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        case.resolver(
            "customer",
            case.context,
        )

    case.loaders["customer"].assert_not_called()
    case.loaders["property"].assert_not_called()

# Status architecture regression tests.
# Resolvers expose data; they do not claim execution or authorise a Step.

@pytest.mark.parametrize(
    "ticket_status, closure_reason, job_status, job_outcome",
    [
        ("open", None, "idle", None),
        ("in_progress", None, "running", None),
        ("in_progress", None, "waiting", None),
        ("closed", "completed", "completed", None),
        ("closed", "declined", "completed", "declined"),
        ("closed", "cancelled", "idle", None),
        ("closed", "unable_to_complete", "failed", None),
    ],
    ids=[
        "received", "executing", "waiting", "fulfilled",
        "declined", "cancelled_before_start", "unable_to_complete",
    ],
)
def test_resolve_lifecycle_fields(
    context, ticket_status, closure_reason, job_status, job_outcome,
):
    """Return the exact lifecycle and outcome from a supplied snapshot."""
    data = context.model_dump(mode="json")
    data["state_data"]["ticket"].update(
        status=ticket_status,
        closure_reason=closure_reason,
    )
    job = data["state_data"]["jobs"][0]
    job.update(status=job_status, outcome=job_outcome)
    job["steps"][0].update(
        status=job_status,
        step_run_id=None if job_status == "idle" else str(uuid4()),
        outcome=job_outcome,
    )
    snapshot = StepExecutionContext.model_validate_json(json.dumps(data))
    before = snapshot.model_dump(mode="json")
    resolver = StateInputResolver()

    ticket = resolver("ticket_progress", snapshot)
    progress = resolver("job_progress", snapshot)

    assert ticket["status"] == ticket_status
    assert ticket["closure_reason"] == closure_reason
    assert progress["status"] == job_status
    assert progress["outcome"] == job_outcome
    assert progress["steps"][0]["outcome"] == job_outcome
    assert snapshot.model_dump(mode="json") == before


@pytest.mark.parametrize("decision", ["pending", "approved", "declined"])
def test_resolve_approval_decision(output_case, decision):
    """A business decision can arrive while the logical Step is waiting."""
    case = output_case
    data = case.context.model_dump(mode="json")
    job = data["state_data"]["jobs"][0]
    job["status"] = "waiting"
    job["steps"][0].update(status="waiting", step_run_id=str(uuid4()))
    context = StepExecutionContext.model_validate_json(json.dumps(data))

    approval_id = uuid4()
    case.output.type = "reference"
    case.output.value_json = {"entity": "Approval", "id": str(approval_id)}
    approval = SimpleNamespace(id=approval_id, decision=decision)
    case.reference_resolver.return_value = approval

    before = context.model_dump(mode="json")
    result = case.resolver("result", context)

    assert result is approval
    assert result.decision == decision
    case.reference_resolver.assert_called_once_with(
        "Approval", approval_id, context,
    )
    assert context.model_dump(mode="json") == before


def test_output_from_later_job_is_not_available(output_case):
    """The selected output must still belong to the current or earlier Job."""
    case = output_case
    later_job_id = uuid4()
    data = case.context.model_dump(mode="json")
    data["state_data"]["jobs"].append({
        "id": str(later_job_id),
        "workflow_id": str(uuid4()),
        "status": "idle",
        "steps": [{"key": "arrange_appointment", "status": "idle"}],
    })
    context = StepExecutionContext.model_validate_json(json.dumps(data))
    case.output.job_id = later_job_id

    with pytest.raises(ValueError, match="current or earlier Job"):
        case.resolver("result", context)

    case.reference_resolver.assert_not_called()
    case.file_resolver.assert_not_called()

