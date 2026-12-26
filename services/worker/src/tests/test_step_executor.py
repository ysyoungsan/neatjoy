
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.reconciliation import ReconciliationEvidence, ReconciliationResult
from backend_core.schemas.recovery_action import RecoveryActionData
from backend_core.schemas.workflow import (
    StepDefinition,
    StepResult,
)

from backend_core.schemas.state import StateData

from executors.step_executor import (
    MISSING_INPUT,
    StepExecutor,
)
from handlers.registry import HandlerRegistry
from schemas import ReconciliationOwnership, StepExecutionContext
from services.lease_renewal import LeaseRenewalError, LeaseRenewalService


# Fixtures

@pytest.fixture
def step():
    return StepDefinition(
        key="validate_request",
        type="function",
        handler="validate_request",
        inputs=[
            {
                "key": "booking_request",
                "source": "ticket",
            }
        ],
    )


@pytest.fixture
def context(step):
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
                        "key": step.key,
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


@pytest.fixture
def registry():
    return HandlerRegistry()


@pytest.fixture
def executor(registry):
    return StepExecutor(
        handler_registry=registry,
    )


@pytest.fixture
def provisioner(executor, monkeypatch):
    mock = Mock(
        return_value={
            "booking_request": {
                "bathrooms": 2,
            }
        }
    )

    monkeypatch.setattr(
        executor,
        "_provision_inputs",
        mock,
    )

    return mock


@pytest.fixture
def conditional_step(step):
    data = step.model_dump(mode="json")

    data["transitions"] = {
        "valid": "assess_condition",
        "missing_information": "request_information",
        "unsupported_service": "$declined",
    }

    return StepDefinition.model_validate(data)



# Output validation fixtures

@pytest.fixture
def output_step(step):
    data = step.model_dump(mode="json")

    data["outputs"] = [
        {
            "key": "assessment",
            "type": "value",
            "required": True,
        },
        {
            "key": "approval",
            "type": "reference",
            "entity": "Approval",
            "required": True,
        },
        {
            "key": "quote_file",
            "type": "file",
            "required": True,
        },
    ]

    return StepDefinition.model_validate(data)


@pytest.fixture
def valid_outputs():
    return {
        "assessment": {
            "condition": "regular",
        },
        "approval": {
            "entity": "Approval",
            "id": str(uuid4()),
        },
        "quote_file": {
            "bucket": "quotes",
            "path": "quote.pdf",
        },
    }


@pytest.fixture
def execute_output_result(
    registry,
    executor,
    context,
    provisioner,
):
    def run(step, outputs, status="completed"):
        result = StepResult(
            status=status,
            outputs=outputs,
        )

        registry.register(
            step.handler,
            Mock(return_value=result),
        )

        return executor.execute(
            step,
            context,
        )

    return run



# Test 1: Successful handler execution

def test_execute_handler(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    expected = StepResult(
        status="completed",
    )

    handler = Mock(return_value=expected)

    registry.register(
        "validate_request",
        handler,
    )

    result = executor.execute(step, context)

    assert result == expected

    provisioner.assert_called_once_with(
        step,
        context,
    )

    handler.assert_called_once_with(
        provisioner.return_value
    )


# Test 2: Unknown handler

def test_unknown_handler(
    step,
    context,
    executor,
    provisioner,
):
    with pytest.raises(
        KeyError,
        match="Unknown handler",
    ):
        executor.execute(step, context)

    provisioner.assert_not_called()


# Test 3: Invalid handler result

def test_invalid_handler_result(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    registry.register(
        "validate_request",
        Mock(return_value=None),
    )

    with pytest.raises(
        TypeError,
        match="Handler must return StepResult",
    ):
        executor.execute(step, context)


# Test 4: Handler execution error

def test_handler_execution_error(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    registry.register(
        "validate_request",
        Mock(
            side_effect=RuntimeError(
                "Handler execution failed"
            )
        ),
    )

    with pytest.raises(
        RuntimeError,
        match="Handler execution failed",
    ):
        executor.execute(step, context)


# Test 5: Input provisioning error

def test_input_provisioning_error(
    step,
    context,
    registry,
    executor,
    provisioner,
):
    handler = Mock()

    registry.register(
        "validate_request",
        handler,
    )

    provisioner.side_effect = ValueError(
        "Required input is missing"
    )

    with pytest.raises(
        ValueError,
        match="Required input is missing",
    ):
        executor.execute(step, context)

    handler.assert_not_called()



# Test 6: Provision inputs from multiple sources

def test_provision_multiple_inputs(
    step,
    context,
    registry,
):
    data = step.model_dump(mode="json")

    data["inputs"].extend([
        {
            "key": "pricing_rules",
            "source": "context",
        },
        {
            "key": "condition_assessment",
            "source": "output",
        },
    ])

    step = StepDefinition.model_validate(data)

    ticket_resolver = Mock(
        return_value={"bathrooms": 2}
    )

    context_resolver = Mock(
        return_value={"price_per_bathroom": 75}
    )

    output_resolver = Mock(
        return_value={"condition": "regular"}
    )

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": ticket_resolver,
            "context": context_resolver,
            "output": output_resolver,
        },
    )

    executor.execute(step, context)

    ticket_resolver.assert_called_once_with(
        "booking_request",
        context,
    )

    context_resolver.assert_called_once_with(
        "pricing_rules",
        context,
    )

    output_resolver.assert_called_once_with(
        "condition_assessment",
        context,
    )

    handler.assert_called_once_with({
        "booking_request": {"bathrooms": 2},
        "pricing_rules": {"price_per_bathroom": 75},
        "condition_assessment": {"condition": "regular"},
    })


# Test 7: Required and optional missing inputs

@pytest.mark.parametrize("required", [True, False])
def test_missing_input(
    step,
    context,
    registry,
    required,
):
    data = step.model_dump(mode="json")
    data["inputs"][0]["required"] = required

    step = StepDefinition.model_validate(data)

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": Mock(return_value=MISSING_INPUT),
        },
    )

    if required:
        with pytest.raises(
            ValueError,
            match="Required input is missing",
        ):
            executor.execute(step, context)

        handler.assert_not_called()

    else:
        executor.execute(step, context)

        handler.assert_called_once_with({})


# Test 8: Unregistered input resolver

@pytest.mark.parametrize("required", [True, False])
def test_unregistered_input_resolver(
    step,
    context,
    registry,
    required,
):
    data = step.model_dump(mode="json")
    data["inputs"][0]["required"] = required

    step = StepDefinition.model_validate(data)

    handler = Mock()

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
    )

    with pytest.raises(
        ValueError,
        match="No input resolver registered",
    ):
        executor.execute(step, context)

    handler.assert_not_called()


# Test 9: Resolver execution error

def test_resolver_execution_error(
    step,
    context,
    registry,
):
    handler = Mock()

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
        input_resolvers={
            "ticket": Mock(
                side_effect=RuntimeError(
                    "Database connection failed"
                )
            ),
        },
    )

    with pytest.raises(
        RuntimeError,
        match="Database connection failed",
    ):
        executor.execute(step, context)

    handler.assert_not_called()


# Test 10: No declared inputs

def test_no_declared_inputs(
    step,
    context,
    registry,
):
    data = step.model_dump(mode="json")
    data["inputs"] = []

    step = StepDefinition.model_validate(data)

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register(step.handler, handler)

    executor = StepExecutor(
        handler_registry=registry,
    )

    executor.execute(step, context)

    handler.assert_called_once_with({})


# Test 11: Valid conditional outcomes

@pytest.mark.parametrize(
    "outcome",
    [
        "valid",
        "missing_information",
        "unsupported_service",
    ],
)
def test_valid_conditional_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    outcome,
):
    expected = StepResult(
        status="completed",
        outcome=outcome,
    )

    registry.register(
        conditional_step.handler,
        Mock(return_value=expected),
    )

    result = executor.execute(
        conditional_step,
        context,
    )

    assert result == expected


# Test 12: Invalid conditional outcomes

@pytest.mark.parametrize(
    "outcome",
    [None, "unknown_outcome"],
)
def test_invalid_conditional_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    outcome,
):
    registry.register(
        conditional_step.handler,
        Mock(
            return_value=StepResult(
                status="completed",
                outcome=outcome,
            )
        ),
    )

    with pytest.raises(
        ValueError,
        match="missing or unknown outcome",
    ):
        executor.execute(
            conditional_step,
            context,
        )


# Test 13: Unconditional transitions

@pytest.mark.parametrize(
    "next_target",
    [None, "$next"],
)
@pytest.mark.parametrize(
    "outcome",
    [None, "valid"],
)
def test_unconditional_outcome(
    step,
    context,
    registry,
    executor,
    provisioner,
    next_target,
    outcome,
):
    data = step.model_dump(mode="json")
    data["next"] = next_target

    step = StepDefinition.model_validate(data)

    expected = StepResult(
        status="completed",
        outcome=outcome,
    )

    registry.register(
        step.handler,
        Mock(return_value=expected),
    )

    if outcome is None:
        result = executor.execute(step, context)
        assert result == expected

    else:
        with pytest.raises(
            ValueError,
            match="unexpected outcome",
        ):
            executor.execute(step, context)


# Test 14: Waiting and failed Steps

@pytest.mark.parametrize(
    "status",
    ["waiting", "failed"],
)
@pytest.mark.parametrize(
    "conditional",
    [True, False],
)
def test_unfinished_step_outcome(
    step,
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    status,
    conditional,
):
    selected_step = (
        conditional_step if conditional else step
    )

    expected = StepResult(status=status)

    registry.register(
        selected_step.handler,
        Mock(return_value=expected),
    )

    result = executor.execute(
        selected_step,
        context,
    )

    assert result.status == status
    assert result.outcome is None


# Test 15: Outcome on an unfinished Step

@pytest.mark.parametrize(
    "status",
    ["waiting", "failed"],
)
def test_unexpected_unfinished_outcome(
    conditional_step,
    context,
    registry,
    executor,
    provisioner,
    status,
):
    # model_copy(update=...) bypasses Pydantic validation.
    invalid_result = StepResult(
        status=status,
    ).model_copy(
        update={"outcome": "valid"}
    )

    registry.register(
        conditional_step.handler,
        Mock(return_value=invalid_result),
    )

    with pytest.raises(
        ValueError,
        match="Outcome is only allowed",
    ):
        executor.execute(
            conditional_step,
            context,
        )


# Test 16: Valid outputs

@pytest.mark.parametrize(
    "value",
    [
        {"condition": "regular"},
        None,
        False,
        0,
    ],
)
def test_valid_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["assessment"] = value

    result = execute_output_result(
        output_step,
        valid_outputs,
    )

    assert result.status == "completed"
    assert result.outputs == valid_outputs


# Test 17: Missing required output

@pytest.mark.parametrize(
    "missing_key",
    ["assessment", "approval", "quote_file"],
)
def test_missing_required_output(
    output_step,
    valid_outputs,
    execute_output_result,
    missing_key,
):
    del valid_outputs[missing_key]

    with pytest.raises(
        ValueError,
        match="Required output is missing",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 18: Missing optional output

def test_missing_optional_output(
    output_step,
    valid_outputs,
    execute_output_result,
):
    data = output_step.model_dump(mode="json")

    data["outputs"][2]["required"] = False

    step = StepDefinition.model_validate(data)

    del valid_outputs["quote_file"]

    result = execute_output_result(
        step,
        valid_outputs,
    )

    assert result.status == "completed"
    assert "quote_file" not in result.outputs


# Test 19: Waiting Step outputs

@pytest.mark.parametrize(
    "include_approval",
    [True, False],
)
def test_waiting_step_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    include_approval,
):
    outputs = {}

    if include_approval:
        outputs["approval"] = valid_outputs["approval"]

    result = execute_output_result(
        output_step,
        outputs,
        status="waiting",
    )

    assert result.status == "waiting"
    assert result.outputs == outputs


# Test 20: Undeclared output

@pytest.mark.parametrize(
    "status",
    ["completed", "waiting"],
)
def test_undeclared_output(
    output_step,
    valid_outputs,
    execute_output_result,
    status,
):
    valid_outputs["unknown_output"] = "unexpected"

    with pytest.raises(
        ValueError,
        match="undeclared output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
            status=status,
        )


# Test 21: Invalid reference output

@pytest.mark.parametrize(
    "status",
    ["completed", "waiting"],
)
@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        {
            "entity": "Quote",
            "id": str(uuid4()),
        },
        {
            "entity": "Approval",
        },
        {
            "entity": "Approval",
            "id": "invalid_uuid",
        },
    ],
)
def test_invalid_step_reference_output(
    output_step,
    valid_outputs,
    execute_output_result,
    status,
    value,
):
    valid_outputs["approval"] = value

    with pytest.raises(
        ValueError,
        match="invalid reference output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
            status=status,
        )


# Test 22: Invalid file output

@pytest.mark.parametrize(
    "value",
    [
        {},
        {"bucket": "quotes"},
        {
            "bucket": " ",
            "path": "quote.pdf",
        },
    ],
)
def test_invalid_step_file_output(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["quote_file"] = value

    with pytest.raises(
        ValueError,
        match="invalid file output",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 23: Invalid JSON output

@pytest.mark.parametrize(
    "value",
    [
        object(),
        (1, 2),
        {1: "invalid key"},
        float("nan"),
        {"nested": [float("inf")]},
    ],
)
def test_invalid_json_output(
    output_step,
    valid_outputs,
    execute_output_result,
    value,
):
    valid_outputs["assessment"] = value

    with pytest.raises(
        ValueError,
        match="output must be JSON-compatible",
    ):
        execute_output_result(
            output_step,
            valid_outputs,
        )


# Test 24: Failed Step outputs

@pytest.mark.parametrize(
    "has_outputs",
    [True, False],
)
def test_failed_step_outputs(
    output_step,
    valid_outputs,
    execute_output_result,
    has_outputs,
):
    outputs = valid_outputs if has_outputs else {}

    if has_outputs:
        with pytest.raises(
            ValueError,
            match="Failed steps cannot produce outputs",
        ):
            execute_output_result(
                output_step,
                outputs,
                status="failed",
            )

    else:
        result = execute_output_result(
            output_step,
            outputs,
            status="failed",
        )

        assert result.status == "failed"
        assert result.outputs == {}


# Test 25: Approval decisions are business outcomes, not execution statuses.

@pytest.fixture
def approval_step():
    return StepDefinition.model_validate({
        "key": "customer_approval",
        "type": "approval",
        "handler": "request_quote_approval",
        "transitions": {
            "approved": "$next",
            "declined": "$declined",
        },
        "outputs": [
            {
                "key": "approval",
                "type": "reference",
                "entity": "Approval",
            },
        ],
    })


@pytest.fixture
def approval_context(context, approval_step):
    data = context.model_dump(mode="json")
    data["state_data"]["jobs"][0]["steps"][0].update(
        key=approval_step.key,
        status="running",
        step_run_id=str(uuid4()),
    )
    return StepExecutionContext.model_validate(data)


@pytest.mark.parametrize("outcome", ["approved", "declined"])
def test_approval_business_outcome(approval_step, registry, executor, approval_context, outcome):
    approval = {"entity": "Approval", "id": str(uuid4())}
    handler = Mock(return_value=StepResult(
        status="completed", outcome=outcome, outputs={"approval": approval},
    ))
    registry.register(approval_step.handler, handler)

    result = executor.execute(approval_step, approval_context)

    assert result.status == "completed"
    assert result.outcome == outcome
    assert result.outputs == {"approval": approval}
    handler.assert_called_once_with({})


def test_declined_approval_requires_declared_outputs(approval_step, registry, executor, approval_context):
    registry.register(approval_step.handler, Mock(return_value=StepResult(
        status="completed", outcome="declined",
    )))

    with pytest.raises(ValueError, match="Required output is missing: approval"):
        executor.execute(approval_step, approval_context)


# Test 26: Preserve the exact outcome keys of historical pinned definitions.
# The legacy spelling is allowed only when the pinned definition declares it.

@pytest.mark.parametrize(
    "pinned_outcome, handler_outcome, accepted",
    [
        ("rejected", "rejected", True),
        ("rejected", "declined", False),
        ("declined", "rejected", False),
    ],
    ids=["legacy_exact_match", "legacy_not_implicitly_remapped", "new_not_implicitly_remapped"],
)
def test_pinned_approval_outcome_compatibility(
    approval_step, registry, executor, approval_context, pinned_outcome, handler_outcome, accepted,
):
    data = approval_step.model_dump(mode="json")
    data["transitions"] = {"approved": "$next", pinned_outcome: "$declined"}
    pinned_step = StepDefinition.model_validate(data)
    expected = StepResult(
        status="completed",
        outcome=handler_outcome,
        outputs={"approval": {"entity": "Approval", "id": str(uuid4())}},
    )
    handler = Mock(return_value=expected)
    registry.register(pinned_step.handler, handler)

    if accepted:
        assert executor.execute(pinned_step, approval_context) == expected
    else:
        with pytest.raises(ValueError, match="missing or unknown outcome"):
            executor.execute(pinned_step, approval_context)
    handler.assert_called_once_with({})


# Test 27: Invalid lifecycle values cannot bypass StepResult validation.

@pytest.mark.parametrize(
    "invalid_status",
    ["declined", "running", "yielded", "interrupted", "recovery_required"],
)
def test_invalid_handler_result_status(
    step, registry, executor, context, provisioner, invalid_status,
):
    invalid_result = StepResult(status="completed").model_copy(
        update={"status": invalid_status}
    )
    registry.register(step.handler, Mock(return_value=invalid_result))

    with pytest.raises(ValidationError, match="status"):
        executor.execute(step, context)


# Stage 9B: reconcile only through the active, verified probe boundary.
# Database/heartbeat integration is exercised in test_job_recovery_service.



@pytest.fixture
def reconciliation_case(output_step, context, registry, valid_outputs):
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    definition = output_step.model_dump(mode="json")
    definition.update(handler="investigated_handler", recovery={"policy": "reconcile"},
                      transitions={"valid": "$next", "declined": "$declined"})
    step = StepDefinition.model_validate(definition)
    source_id, target_id, source_attempt_id, target_attempt_id, block_id, action_id = (uuid4() for _ in range(6))
    state = context.state_data.model_dump(mode="json")
    state["jobs"][0]["job_context_id"] = str(uuid4())
    state["jobs"][0]["steps"][0].update(status="running", step_run_id=str(source_id))
    progress = StateData.model_validate(state)
    operation_key = f"{context.job_id}:{step.key}"
    block = ExecutionBlock(id=block_id, job_id=context.job_id, step_key=step.key,
                           source_step_run_id=source_id, policy="reconcile",
                           created_at=now - timedelta(seconds=30),
                           error=ErrorData(code="lease_expired", message="Expired."))
    action = RecoveryActionData(
        id=action_id, kind="reconciliation", job_id=context.job_id, step_key=step.key,
        execution_block_id=block.id, source_job_attempt_id=source_attempt_id,
        source_step_run_id=source_id, target_job_attempt_id=target_attempt_id,
        target_step_run_id=target_id, created_at=block.created_at,
        not_before=now, authorised_at=now,
    )
    ownership = ReconciliationOwnership(action, block, step, operation_key, 1, progress,
                                        now + timedelta(seconds=60))
    evidence = ReconciliationEvidence(source="provider", operation_key=operation_key,
                                      reference="receipt-123", observed_at=now)
    completed = ReconciliationResult(source_step_run_id=source_id,
        reconciliation_step_run_id=target_id, outcome="confirmed_completed", evidence=[evidence],
        step_result=StepResult(status="completed", outcome="valid", outputs=valid_outputs))
    normal, probe, resolver = Mock(), Mock(return_value=completed), Mock()
    registry.register(step.handler, normal, reconciliation_handler=probe)
    executor = StepExecutor(registry, {"ticket": resolver})
    heartbeat = Mock(spec=LeaseRenewalService)
    heartbeat.verify_reconciliation_ownership.return_value = ownership
    return SimpleNamespace(registry=registry, executor=executor, heartbeat=heartbeat,
                           ownership=ownership, normal=normal, probe=probe, resolver=resolver,
                           result=completed, evidence=evidence)


@pytest.mark.parametrize("outcome", ["confirmed_completed", "confirmed_no_effect", "unresolved"])
def test_execute_reconciliation_returns_valid_findings(reconciliation_case, outcome):
    case = reconciliation_case
    ownership = case.ownership
    expected = ReconciliationResult.model_validate({**dict(case.result), "outcome": outcome,
        "step_result": case.result.step_result if outcome == "confirmed_completed" else None,
        "evidence": [] if outcome == "unresolved" else [case.evidence]})
    case.probe.return_value = expected
    case.heartbeat.verify_reconciliation_ownership.side_effect = [
        ownership, replace(ownership, lease_expires_at=ownership.lease_expires_at + timedelta(seconds=15)),
    ]
    result = case.executor.execute_reconciliation(case.heartbeat)
    assert result == expected and result is not expected
    job = ownership.state_data.jobs[0]
    action = ownership.action
    case.probe.assert_called_once_with({
        "ticket_id": str(ownership.state_data.ticket.id), "job_id": str(job.id),
        "workflow_id": str(job.workflow_id), "job_context_id": str(job.job_context_id),
        "step_key": ownership.step.key, "recovery_action_id": str(action.id),
        "source_job_attempt_id": str(action.source_job_attempt_id),
        "source_step_run_id": str(action.source_step_run_id),
        "reconciliation_job_attempt_id": str(action.target_job_attempt_id),
        "reconciliation_step_run_id": str(action.target_step_run_id),
        "operation_key": ownership.operation_key,
    })
    assert case.heartbeat.verify_reconciliation_ownership.call_count == 2
    assert all(call.kwargs == {"handler_registry": case.registry}
               for call in case.heartbeat.verify_reconciliation_ownership.call_args_list)
    assert case.heartbeat.assert_healthy.call_count == 3
    case.normal.assert_not_called()
    case.resolver.assert_not_called()
    case.heartbeat.stop.assert_not_called()
    case.heartbeat.start.assert_not_called()


def test_reconciliation_inputs_and_result_are_independent(reconciliation_case):
    case = reconciliation_case
    before = case.ownership.state_data.model_copy(deep=True)
    def probe(inputs):
        inputs["source_step_run_id"] = str(uuid4())
        inputs["operation_key"] = "unrelated"
        return case.result
    case.probe.side_effect = probe
    result = case.executor.execute_reconciliation(case.heartbeat)
    assert case.ownership.state_data == before
    assert result.source_step_run_id == case.ownership.action.source_step_run_id
    case.result.step_result.outputs["assessment"]["condition"] = "changed"
    case.result.evidence.clear()
    assert result.step_result.outputs["assessment"]["condition"] == "regular"
    assert result.evidence == [case.evidence]


def test_normal_execution_rejects_reconciliation_ownership(reconciliation_case):
    case = reconciliation_case
    with pytest.raises(TypeError, match="Normal execution requires StepExecutionContext"):
        case.executor.execute(case.ownership.step, case.ownership)
    case.normal.assert_not_called()
    case.probe.assert_not_called()
    case.resolver.assert_not_called()


@pytest.mark.parametrize("result", [None, {}, StepResult(status="completed"), "unresolved"])
def test_reconciliation_requires_result_contract(reconciliation_case, result):
    case = reconciliation_case
    case.probe.return_value = result
    with pytest.raises(TypeError, match="must return ReconciliationResult"):
        case.executor.execute_reconciliation(case.heartbeat)
    case.probe.assert_called_once()
    case.normal.assert_not_called()
    assert case.heartbeat.verify_reconciliation_ownership.call_count == 1


@pytest.mark.parametrize("problem,message", [
    ("source", "StepRun identities"), ("target", "StepRun identities"),
    ("operation", "operation_key"), ("same_id", "must be different"),
    ("missing_evidence", "require evidence"), ("invalid_outcome", "outcome"),
    ("missing_result", "completed StepResult"), ("waiting_result", "completed StepResult"),
    ("invalid_evidence", "Identifier must be non-blank"),
    ("unexpected_result", "only allowed for confirmed_completed"),
])
def test_reconciliation_revalidates_finding_and_identity(reconciliation_case, problem, message):
    case = reconciliation_case
    result = case.result
    updates = {
        "source": {"source_step_run_id": uuid4()}, "target": {"reconciliation_step_run_id": uuid4()},
        "operation": {"evidence": [case.evidence.model_copy(update={"operation_key": "other"})]},
        "same_id": {"source_step_run_id": result.reconciliation_step_run_id},
        "missing_evidence": {"evidence": []}, "invalid_outcome": {"outcome": "completed"},
        "missing_result": {"step_result": None},
        "waiting_result": {"step_result": StepResult(status="waiting")},
        "invalid_evidence": {"evidence": [case.evidence.model_copy(update={"reference": " "})]},
        "unexpected_result": {"outcome": "unresolved"},
    }
    case.probe.return_value = result.model_copy(update=updates[problem])
    with pytest.raises(ValueError, match=message):
        case.executor.execute_reconciliation(case.heartbeat)
    case.normal.assert_not_called()
    case.probe.assert_called_once()


@pytest.mark.parametrize("problem,message", [
    ("missing_outcome", "missing or unknown outcome"), ("unknown_outcome", "missing or unknown outcome"),
    ("missing_output", "Required output is missing"), ("undeclared_output", "undeclared output"),
    ("reference_entity", "invalid reference output entity"), ("reference_id", "invalid reference output ID"),
    ("file_path", "invalid file output path"), ("json", "JSON-compatible"),
    ("nan", "JSON-compatible"),
])
def test_reconstructed_result_obeys_pinned_step_contract(reconciliation_case, problem, message):
    case = reconciliation_case
    result = case.result.step_result.model_copy(deep=True)
    if problem in ("missing_outcome", "unknown_outcome"):
        result.outcome = None if problem == "missing_outcome" else "unknown"
    elif problem == "missing_output":
        del result.outputs["assessment"]
    elif problem == "undeclared_output":
        result.outputs["extra"] = 1
    elif problem == "reference_entity":
        result.outputs["approval"]["entity"] = "Quote"
    elif problem == "reference_id":
        result.outputs["approval"]["id"] = "invalid"
    elif problem == "file_path":
        result.outputs["quote_file"]["path"] = " "
    else:
        result.outputs["assessment"] = object() if problem == "json" else float("nan")
    case.probe.return_value = case.result.model_copy(update={"step_result": result})
    with pytest.raises(ValueError, match=message):
        case.executor.execute_reconciliation(case.heartbeat)
    case.normal.assert_not_called()
    case.resolver.assert_not_called()


@pytest.mark.parametrize("phase", ["pre_verify", "pre_call", "post_call", "post_verify", "final_health"])
def test_reconciliation_fails_closed_on_ownership_or_heartbeat_loss(reconciliation_case, phase):
    case = reconciliation_case
    error = LeaseRenewalError("Ownership lost")
    if phase in ("pre_verify", "post_verify"):
        case.heartbeat.verify_reconciliation_ownership.side_effect = [error] if phase == "pre_verify" else [case.ownership, error]
    else:
        n = {"pre_call": 0, "post_call": 1, "final_health": 2}[phase]
        case.heartbeat.assert_healthy.side_effect = [None] * n + [error]
    with pytest.raises(LeaseRenewalError, match="Ownership lost"):
        case.executor.execute_reconciliation(case.heartbeat)
    assert case.probe.call_count == int(phase not in ("pre_verify", "pre_call"))
    case.normal.assert_not_called()


@pytest.mark.parametrize("field", ["action", "block", "step", "state_version", "state_data", "operation_key"])
def test_reconciliation_rejects_changed_snapshot_after_handler(reconciliation_case, field):
    case = reconciliation_case
    original = case.ownership
    changed = {
        "action": original.action.model_copy(update={"id": uuid4()}),
        "block": original.block.model_copy(update={"id": uuid4()}),
        "step": original.step.model_copy(update={"handler": "other_handler"}),
        "state_version": original.state_version + 1,
        "state_data": original.state_data.model_copy(update={"outputs": {"extra": uuid4()}}),
        "operation_key": "other",
    }[field]
    case.heartbeat.verify_reconciliation_ownership.side_effect = [original, replace(original, **{field: changed})]
    with pytest.raises(ValueError, match="ownership changed"):
        case.executor.execute_reconciliation(case.heartbeat)
    case.probe.assert_called_once()
    case.normal.assert_not_called()


def test_probe_exception_is_not_translated_to_a_business_finding(reconciliation_case):
    case = reconciliation_case
    case.probe.side_effect = TimeoutError("Provider unavailable")
    with pytest.raises(TimeoutError, match="Provider unavailable"):
        case.executor.execute_reconciliation(case.heartbeat)
    case.normal.assert_not_called()
    case.probe.assert_called_once()
    assert case.heartbeat.verify_reconciliation_ownership.call_count == 1


def test_missing_probe_never_falls_back_to_normal_execution(reconciliation_case):
    case = reconciliation_case
    registry = HandlerRegistry()
    registry.register(case.ownership.step.handler, case.normal, retry_safe=True)
    executor = StepExecutor(registry, {"ticket": case.resolver})
    with pytest.raises(KeyError, match="No reconciliation handler registered"):
        executor.execute_reconciliation(case.heartbeat)
    case.normal.assert_not_called()
    case.probe.assert_not_called()
    case.resolver.assert_not_called()
