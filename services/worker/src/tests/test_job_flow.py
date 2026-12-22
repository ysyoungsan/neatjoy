import pytest

from uuid import uuid4
from unittest.mock import Mock

from backend_core.schemas.workflow import WorkflowDefinition, StepResult
from backend_core.schemas.state import JobProgress

from flows.job_flow import JobFlow
from schemas import JobResult


# Workflow fixture

@pytest.fixture
def workflow():
    return WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "assess_condition",
                "type": "agent",
                "handler": "assess_condition",
                "transitions": {
                    "regular": "generate_quote",
                    "requires_review": "owner_review",
                },
            },
            {
                "key": "owner_review",
                "type": "approval",
                "handler": "request_owner_approval",
                "transitions": {
                    "approved": "generate_quote",
                    "declined": "$declined",
                },
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    })


# Initial JobProgress fixture

@pytest.fixture
def job_progress(workflow):
    return JobProgress.model_validate({
        "id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "job_context_id": None,
        "status": "idle",
        "steps": [
            {
                "key": step.key,
                "status": "idle",
            }
            for step in workflow.steps
        ],
    })


# Test 1: Initial Step selection

def test_initial_step_selection(workflow, job_progress):
    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "assess_condition"



# Test 2: Sequential execution

def test_sequential_execution():
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
            {
                "key": "send_quote",
                "type": "function",
                "handler": "send_quote",
            },
        ],
    })

    job_progress = JobProgress.model_validate({
        "id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "status": "running",
        "steps": [
            {
                "key": "generate_quote",
                "status": "completed",
                "step_run_id": str(uuid4()),
            },
            {
                "key": "send_quote",
                "status": "idle",
            },
        ],
    })

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "send_quote"



# Test 3: Explicit next transition

def test_explicit_next_transition():
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "assess_condition",
                "type": "agent",
                "handler": "assess_condition",
                "transitions": {
                    "regular": "automatic_assessment",
                    "requires_review": "manual_assessment",
                },
            },
            {
                "key": "automatic_assessment",
                "type": "function",
                "handler": "automatic_assessment",
                "next": "generate_quote",
            },
            {
                "key": "manual_assessment",
                "type": "function",
                "handler": "manual_assessment",
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    })

    job_progress = JobProgress.model_validate({
        "id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "status": "running",
        "steps": [
            {
                "key": "assess_condition",
                "status": "completed",
                "step_run_id": str(uuid4()),
                "outcome": "regular",
            },
            {
                "key": "automatic_assessment",
                "status": "completed",
                "step_run_id": str(uuid4()),
            },
            {
                "key": "manual_assessment",
                "status": "idle",
            },
            {
                "key": "generate_quote",
                "status": "idle",
            },
        ],
    })

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "generate_quote"


# Test 4: Conditional branching

@pytest.mark.parametrize(
    "outcome, expected_step",
    [
        ("regular", "generate_quote"),
        ("requires_review", "owner_review"),
    ],
)
def test_conditional_branching(workflow, job_progress, outcome, expected_step):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome=outcome,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == expected_step

# Test 5: Conditional merging

@pytest.mark.parametrize(
    "assessment_outcome, owner_outcome",
    [
        ("regular", None),
        ("requires_review", "approved"),
    ],
)
def test_conditional_merging(
    workflow,
    job_progress,
    assessment_outcome,
    owner_outcome,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome=assessment_outcome,
    )

    if assessment_outcome == "requires_review":
        data["steps"][1].update(
            status="completed",
            step_run_id=str(uuid4()),
            outcome=owner_outcome,
        )
    else:
        data["steps"][1].update(
            status="skipped",
            step_run_id=None,
            outcome=None,
        )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "generate_quote"

# Test 6: Skipping unselected Steps

@pytest.mark.parametrize(
    "unselected_status",
    ["idle", "skipped"],
)
def test_skip_unselected_steps(
    workflow,
    job_progress,
    unselected_status,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="regular",
    )

    data["steps"][1].update(
        status=unselected_status,
        step_run_id=None,
        outcome=None,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "generate_quote"

    # Routing must not modify persistent progress.
    assert job_progress.steps[1].status == unselected_status
    assert job_progress.steps[1].step_run_id is None

# Test 7: Waiting for approval

def test_waiting_for_approval(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "waiting"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="requires_review",
    )

    data["steps"][1].update(
        status="waiting",
        step_run_id=str(uuid4()),
        outcome=None,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "waiting"
    assert decision.step is not None
    assert decision.step.key == "owner_review"

    # JobFlow must not advance while approval is pending.
    assert job_progress.steps[1].status == "waiting"
    assert job_progress.steps[1].outcome is None
    assert job_progress.steps[2].status == "idle"

# Test 8: Resuming after approval

def test_resume_after_approval(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "waiting"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="requires_review",
    )

    data["steps"][1].update(
        status="waiting",
        step_run_id=str(uuid4()),
        outcome=None,
    )

    flow = JobFlow()

    # Before approval
    job_progress = JobProgress.model_validate(data)

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "waiting"
    assert decision.step is not None
    assert decision.step.key == "owner_review"

    # Simulate a new StepRun successfully processing the approval
    data["status"] = "running"

    data["steps"][1].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="approved",
    )

    job_progress = JobProgress.model_validate(data)

    # After approval
    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == "generate_quote"

    # Previously completed Steps remain completed.
    assert job_progress.steps[0].status == "completed"
    assert job_progress.steps[1].status == "completed"
    assert job_progress.steps[1].outcome == "approved"

# Test 9: Business decline ($declined)

def test_business_decline(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="requires_review",
    )

    data["steps"][1].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="declined",
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "completed"
    assert decision.job_outcome == "declined"
    assert decision.step is None
    assert job_progress.status == "running"
    assert job_progress.outcome is None

    # Decline is a business outcome, not a technical failure.
    assert job_progress.steps[1].status == "completed"
    assert job_progress.steps[1].outcome == "declined"

    # JobFlow must not advance to generate_quote.
    assert job_progress.steps[2].status == "idle"
    assert job_progress.steps[2].step_run_id is None

# Test 10: Technical failure

def test_technical_failure(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="failed",
        step_run_id=str(uuid4()),
        outcome=None,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "failed"
    assert decision.step is not None
    assert decision.step.key == "assess_condition"

    # Technical failure must not produce a routing outcome.
    assert job_progress.steps[0].outcome is None

    # Subsequent Steps must remain untouched.
    assert job_progress.steps[1].status == "idle"
    assert job_progress.steps[1].step_run_id is None

    assert job_progress.steps[2].status == "idle"
    assert job_progress.steps[2].step_run_id is None

# Test 11: Interrupted execution

def test_interrupted_execution(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="running",
        step_run_id=str(uuid4()),
        outcome=None,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "recovery_required"
    assert decision.step is not None
    assert decision.step.key == "assess_condition"

    # Preserve the existing execution record for recovery.
    assert job_progress.steps[0].status == "running"
    assert job_progress.steps[0].step_run_id is not None
    assert job_progress.steps[0].outcome is None

    # Subsequent Steps must remain untouched.
    assert job_progress.steps[1].status == "idle"
    assert job_progress.steps[2].status == "idle"

# Test 12: Implicit successful completion ($next)

def test_implicit_completion(workflow, job_progress):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="regular",
    )

    data["steps"][1].update(
        status="skipped",
        step_run_id=None,
        outcome=None,
    )

    data["steps"][2].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome=None,
    )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "completed"
    assert decision.step is None

    # The final Step implicitly resolves to $completed.
    assert flow.resolve_transition(
        workflow,
        "generate_quote",
    ) == "$completed"

    # Preserve the progress of completed and skipped Steps.
    assert job_progress.steps[0].status == "completed"
    assert job_progress.steps[1].status == "skipped"
    assert job_progress.steps[2].status == "completed"

    # Routing must not directly modify the Job status.
    assert job_progress.status == "running"

# Test 13: Explicit successful completion ($completed)

def test_explicit_completion():
    workflow = WorkflowDefinition.model_validate({
        "schema_version": 2,
        "steps": [
            {
                "key": "check_request",
                "type": "function",
                "handler": "check_request",
                "transitions": {
                    "already_processed": "$completed",
                    "requires_processing": "process_request",
                },
            },
            {
                "key": "process_request",
                "type": "function",
                "handler": "process_request",
            },
        ],
    })

    job_progress = JobProgress.model_validate({
        "id": str(uuid4()),
        "workflow_id": str(uuid4()),
        "status": "running",
        "steps": [
            {
                "key": "check_request",
                "status": "completed",
                "step_run_id": str(uuid4()),
                "outcome": "already_processed",
            },
            {
                "key": "process_request",
                "status": "idle",
            },
        ],
    })

    flow = JobFlow()

    decision = flow.determine_eligible_step(
        workflow,
        job_progress,
    )

    assert decision.status == "completed"
    assert decision.step is None

    # Verify explicit successful termination.
    assert flow.resolve_transition(
        workflow,
        "check_request",
        "already_processed",
    ) == "$completed"

    # Remaining Steps must not execute.
    assert job_progress.steps[1].status == "idle"
    assert job_progress.steps[1].step_run_id is None

    # Routing must not directly modify persistent progress.
    assert job_progress.status == "running"

# Test 14: Invalid outcomes

@pytest.mark.parametrize(
    "step_key, outcome, error",
    [
        (
            "assess_condition",
            None,
            "missing or unknown outcome",
        ),
        (
            "assess_condition",
            "unknown",
            "missing or unknown outcome",
        ),
        (
            "generate_quote",
            "approved",
            "unexpected outcome",
        ),
    ],
    ids=[
        "missing_outcome",
        "unknown_outcome",
        "unexpected_outcome",
    ],
)
def test_invalid_outcome(
    workflow,
    job_progress,
    step_key,
    outcome,
    error,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    if step_key == "generate_quote":
        data["steps"][0].update(
            status="completed",
            step_run_id=str(uuid4()),
            outcome="regular",
        )

        data["steps"][1].update(
            status="skipped",
            step_run_id=None,
            outcome=None,
        )

    for step in data["steps"]:
        if step["key"] == step_key:
            step.update(
                status="completed",
                step_run_id=str(uuid4()),
                outcome=outcome,
            )
            break

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    # Verify transition validation.
    with pytest.raises(ValueError, match=error):
        flow.resolve_transition(
            workflow,
            step_key,
            outcome,
        )

    # Verify JobFlow rejects invalid saved outcomes.
    with pytest.raises(ValueError, match=error):
        flow.determine_eligible_step(
            workflow,
            job_progress,
        )

# Test 15: Workflow and State mismatch

@pytest.mark.parametrize(
    "mismatch",
    [
        "missing_step",
        "extra_step",
        "incorrect_step_key",
        "incorrect_step_order",
    ],
)
def test_workflow_state_mismatch(
    workflow,
    job_progress,
    mismatch,
):
    data = job_progress.model_dump(mode="json")

    if mismatch == "missing_step":
        data["steps"].pop()

    elif mismatch == "extra_step":
        data["steps"].append({
            "key": "unexpected_step",
            "status": "idle",
        })

    elif mismatch == "incorrect_step_key":
        data["steps"][0]["key"] = "unknown_step"

    elif mismatch == "incorrect_step_order":
        data["steps"][0], data["steps"][1] = (
            data["steps"][1],
            data["steps"][0],
        )

    job_progress = JobProgress.model_validate(data)

    flow = JobFlow()

    with pytest.raises(
        ValueError,
        match="Workflow and State steps do not match",
    ):
        flow.determine_eligible_step(
            workflow,
            job_progress,
        )


# Test 16: CrewAI Flow initialization

def test_flow_initialization(workflow, job_progress):
    flow = JobFlow(
        step_executor=Mock(
            side_effect=[
                StepResult(
                    status="completed",
                    outcome="regular",
                ),
                StepResult(status="completed"),
            ]
        )
    )

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    assert isinstance(result, JobResult)
    assert result.status == "completed"
    assert result.job == flow.state.job
    assert result.job is not flow.state.job

    assert flow.state.workflow == workflow

    job = flow.state.job

    assert job is not None
    assert job.id == job_progress.id
    assert job.workflow_id == job_progress.workflow_id
    assert job.status == "completed"

    assert job.steps[0].status == "completed"
    assert job.steps[0].outcome == "regular"

    assert job.steps[1].status == "skipped"
    assert job.steps[2].status == "completed"


# Test 17: Event-driven Step selection

@pytest.mark.parametrize(
    "outcome, expected_step",
    [
        ("regular", "generate_quote"),
        ("requires_review", "owner_review"),
    ],
)
def test_flow_select_step(
    workflow,
    job_progress,
    outcome,
    expected_step,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome=outcome,
    )

    job_progress = JobProgress.model_validate(data)

    # Yield after the selected Step so the routing decision is preserved.
    step_result = StepResult(status="waiting")

    mock_executor = Mock(side_effect=[step_result])

    flow = JobFlow(step_executor=mock_executor)

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    assert isinstance(result, JobResult)
    assert result.status == "waiting"
    assert result.job == flow.state.job
    assert flow.state.step_result == step_result

    decision = flow.state.routing_decision

    assert decision is not None
    assert decision.status == "ready"
    assert decision.step is not None
    assert decision.step.key == expected_step

    mock_executor.assert_called_once_with(decision.step)

    job = flow.state.job
    assert job is not None
    assert job.status == "waiting"

    selected_step = next(
        step for step in job.steps if step.key == expected_step
    )
    assert selected_step.status == "waiting"
    assert selected_step.step_run_id is not None
    assert selected_step.outcome is None


# Test 18: CrewAI conditional routing

@pytest.mark.parametrize(
    "step_status, outcome, quote_completed, expected_status",
    [
        ("waiting", None, False, "waiting"),
        ("running", None, False, "recovery_required"),
        ("failed", None, False, "failed"),
        ("completed", "declined", False, "completed"),
        ("completed", "approved", True, "completed"),
    ],
)
def test_flow_route_step(
    workflow,
    job_progress,
    step_status,
    outcome,
    quote_completed,
    expected_status,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = (
        "waiting" if step_status == "waiting" else "running"
    )

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="requires_review",
    )

    data["steps"][1].update(
        status=step_status,
        step_run_id=str(uuid4()),
        outcome=outcome,
    )

    if quote_completed:
        data["steps"][2].update(
            status="completed",
            step_run_id=str(uuid4()),
        )

    job_progress = JobProgress.model_validate(data)

    mock_executor = Mock(
        side_effect=AssertionError("No Step should execute")
    )

    flow = JobFlow(step_executor=mock_executor)

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    assert isinstance(result, JobResult)
    assert result.status == expected_status
    # The caller's original progress remains unchanged. The runtime result
    # must match the replayed logical status, except for recovery_required.
    expected_job = job_progress.model_dump(mode="json")
    if expected_status != "recovery_required":
        expected_job["status"] = expected_status
    expected_job["outcome"] = "declined" if outcome == "declined" else None
    assert result.job == JobProgress.model_validate(expected_job)
    assert result.job == flow.state.job
    assert result.job is not flow.state.job
    assert job_progress.model_dump(mode="json") == data

    decision = flow.state.routing_decision

    assert decision is not None
    assert decision.status == expected_status
    assert decision.job_outcome == expected_job["outcome"]
    mock_executor.assert_not_called()


# Test 19: CrewAI Step execution

@pytest.mark.parametrize(
    "status, outcome",
    [
        ("completed", "approved"),
        ("waiting", None),
        ("failed", None),
    ],
)
def test_flow_execute_step(
    workflow,
    job_progress,
    status,
    outcome,
):
    data = job_progress.model_dump(mode="json")

    data["status"] = "running"

    data["steps"][0].update(
        status="completed",
        step_run_id=str(uuid4()),
        outcome="requires_review",
    )

    job_progress = JobProgress.model_validate(data)

    step_result = StepResult(
        status=status,
        outcome=outcome,
    )

    results = [step_result]

    if status == "completed":
        results.append(StepResult(status="completed"))

    mock_executor = Mock(side_effect=results)

    flow = JobFlow(
        step_executor=mock_executor
    )

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    assert isinstance(result, JobResult)
    assert result.status == status
    assert result.job == flow.state.job

    job = flow.state.job
    assert job is not None
    assert job.status == status

    # Preserve previously completed progress.
    assert job.steps[0] == job_progress.steps[0]

    # Verify the result of the owner review.
    assert job.steps[1].status == status
    assert job.steps[1].outcome == outcome
    assert job.steps[1].step_run_id is not None

    expected_steps = [workflow.steps[1]]

    if status == "completed":
        # Approval advances to generate_quote in the same Flow run.
        expected_steps.append(workflow.steps[2])
        assert job.steps[2].status == "completed"
        assert job.steps[2].step_run_id is not None
        assert job.steps[2].outcome is None
    else:
        # Waiting or failure must stop execution immediately.
        assert job.steps[2].status == "idle"
        assert job.steps[2].step_run_id is None

    # Check exact execution order and arguments, without duplicate calls.
    assert [
        call.args[0]
        for call in mock_executor.call_args_list
    ] == expected_steps
    assert mock_executor.call_count == len(expected_steps)

    # The temporary result is the last Step executed, not always owner_review.
    assert flow.state.step_result == results[-1]


# Test 20: Terminal result processing

@pytest.mark.parametrize(
    "outcome, expected_status, remaining_status",
    [
        ("already_processed", "completed", "skipped"),
        ("unsupported_service", "completed", "idle"),
    ],
)
def test_flow_commit_terminal_result(
    workflow,
    job_progress,
    outcome,
    expected_status,
    remaining_status,
):
    definition = workflow.model_dump(mode="json")

    definition["steps"][0]["transitions"].update({
        "already_processed": "$completed",
        "unsupported_service": "$declined",
    })

    workflow = WorkflowDefinition.model_validate(
        definition
    )

    step_result = StepResult(
        status="completed",
        outcome=outcome,
    )

    mock_executor = Mock(
        return_value=step_result
    )

    flow = JobFlow(
        step_executor=mock_executor
    )

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    mock_executor.assert_called_once_with(
        workflow.steps[0]
    )

    assert isinstance(result, JobResult)
    assert result.status == expected_status
    assert result.job == flow.state.job

    job = result.job
    assert job.status == expected_status
    assert job.outcome == (
        "declined" if outcome == "unsupported_service" else None
    )

    assert job.steps[0].status == "completed"
    assert job.steps[0].outcome == outcome
    assert job.steps[0].step_run_id is not None

    for step in job.steps[1:]:
        assert step.status == remaining_status
        assert step.step_run_id is None
        assert step.outcome is None


# Test 21: Multiple Step execution

@pytest.mark.parametrize(
    "assessment_outcome, owner_result, expected_calls, expected_status",
    [
        (
            "regular",
            None,
            ["assess_condition", "generate_quote"],
            "completed",
        ),
        (
            "requires_review",
            StepResult(status="completed", outcome="approved"),
            ["assess_condition", "owner_review", "generate_quote"],
            "completed",
        ),
        (
            "requires_review",
            StepResult(status="waiting"),
            ["assess_condition", "owner_review"],
            "waiting",
        ),
        (
            "requires_review",
            StepResult(status="completed", outcome="declined"),
            ["assess_condition", "owner_review"],
            "completed",
        ),
    ],
    ids=[
        "regular_path",
        "owner_approved",
        "owner_waiting",
        "owner_declined",
    ],
)
def test_flow_multiple_steps(
    workflow,
    job_progress,
    assessment_outcome,
    owner_result,
    expected_calls,
    expected_status,
):
    results = [
        StepResult(status="completed", outcome=assessment_outcome)
    ]

    if owner_result is not None:
        results.append(owner_result)

    if "generate_quote" in expected_calls:
        results.append(StepResult(status="completed"))

    mock_executor = Mock(side_effect=results)
    flow = JobFlow(step_executor=mock_executor)

    result = flow.kickoff(
        inputs={
            "workflow": workflow.model_dump(mode="json"),
            "job": job_progress.model_dump(mode="json"),
        }
    )

    assert isinstance(result, JobResult)
    assert result.status == expected_status
    assert result.job == flow.state.job

    job = flow.state.job
    assert job is not None
    assert job.status == expected_status
    assert job.outcome == (
        "declined" if owner_result is not None
        and owner_result.outcome == "declined" else None
    )

    actual_calls = [
        call.args[0].key
        for call in mock_executor.call_args_list
    ]

    assert actual_calls == expected_calls
    assert mock_executor.call_count == len(expected_calls)

    assert job.steps[0].status == "completed"
    assert job.steps[0].outcome == assessment_outcome
    assert job.steps[0].step_run_id is not None

    if assessment_outcome == "regular":
        assert job.steps[1].status == "skipped"
        assert job.steps[1].step_run_id is None
        assert job.steps[1].outcome is None
    else:
        assert owner_result is not None
        assert job.steps[1].status == owner_result.status
        assert job.steps[1].outcome == owner_result.outcome
        assert job.steps[1].step_run_id is not None

    if "generate_quote" in expected_calls:
        assert job.steps[2].status == "completed"
        assert job.steps[2].step_run_id is not None
    else:
        assert job.steps[2].status == "idle"
        assert job.steps[2].step_run_id is None


# Test 22: Completed Jobs must not be executed again.

@pytest.mark.parametrize("job_outcome", [None, "declined"])
def test_completed_job_not_executed_again(workflow, job_progress, job_outcome):
    data = job_progress.model_dump(mode="json")
    data.update(status="completed", outcome=job_outcome)
    data["steps"][0].update(
        status="completed", step_run_id=str(uuid4()),
        outcome="requires_review" if job_outcome else "regular",
    )
    if job_outcome == "declined":
        data["steps"][1].update(
            status="completed", step_run_id=str(uuid4()), outcome="declined",
        )
    else:
        data["steps"][1]["status"] = "skipped"
        data["steps"][2].update(status="completed", step_run_id=str(uuid4()))
    saved = JobProgress.model_validate(data)
    executor = Mock(side_effect=AssertionError("Terminal Job must not execute"))
    flow = JobFlow(step_executor=executor)

    decision = flow.determine_eligible_step(workflow, saved)
    assert decision.status == "completed"
    assert decision.job_outcome == job_outcome
    assert decision.step is None
    result = flow.kickoff(inputs={
        "workflow": workflow.model_dump(mode="json"),
        "job": saved.model_dump(mode="json"),
    })
    assert result.status == "completed"
    assert result.job == saved
    assert result.job is not flow.state.job
    executor.assert_not_called()


# Test 23: Legacy pinned Workflow keys are replayed exactly, not renamed.

def test_legacy_pinned_approval_outcome(workflow, job_progress):
    definition = workflow.model_dump(mode="json")
    # Historical Workflow v2 compatibility only; not new approval vocabulary.
    transitions = definition["steps"][1]["transitions"]
    transitions["rejected"] = transitions.pop("declined")
    pinned = WorkflowDefinition.model_validate(definition)
    data = job_progress.model_dump(mode="json")
    data["status"] = "running"
    data["steps"][0].update(
        status="completed", step_run_id=str(uuid4()), outcome="requires_review",
    )
    data["steps"][1].update(
        status="completed", step_run_id=str(uuid4()), outcome="rejected",
    )
    saved = JobProgress.model_validate(data)
    executor = Mock(side_effect=AssertionError("Saved Step must not execute"))
    flow = JobFlow(step_executor=executor)
    decision = flow.determine_eligible_step(pinned, saved)
    assert decision.status == "completed"
    assert decision.job_outcome == "declined"
    assert saved.model_dump(mode="json") == data
    # The new outcome must not silently change the old pinned transition.
    with pytest.raises(ValueError, match="missing or unknown outcome"):
        flow.resolve_transition(pinned, "owner_review", "declined")
    result = flow.kickoff(inputs={
        "workflow": pinned.model_dump(mode="json"), "job": data,
    })
    assert result.status == "completed"
    assert result.job.outcome == "declined"
    assert result.job.steps[1].outcome == "rejected"
    executor.assert_not_called()


# Test 24: A persisted failed Job must not run again.

def test_failed_job_not_executed_again(workflow, job_progress):
    data = job_progress.model_dump(mode="json")
    data["status"] = "failed"
    data["steps"][0].update(status="failed", step_run_id=str(uuid4()))
    saved = JobProgress.model_validate(data)
    executor = Mock(side_effect=AssertionError("Failed Job must not execute"))
    flow = JobFlow(step_executor=executor)
    result = flow.kickoff(inputs={
        "workflow": workflow.model_dump(mode="json"), "job": data,
    })
    assert result.status == "failed"
    assert result.job == saved
    assert result.job.outcome is None
    executor.assert_not_called()


# Test 25: Replay of a waiting Step must return matching logical status.

def test_replay_waiting_step_normalizes_runtime_job(workflow, job_progress):
    data = job_progress.model_dump(mode="json")
    data["status"] = "running"
    data["steps"][0].update(status="waiting", step_run_id=str(uuid4()))
    saved = JobProgress.model_validate(data)
    executor = Mock(side_effect=AssertionError("Waiting Step must not execute"))
    flow = JobFlow(step_executor=executor)
    decision = flow.determine_eligible_step(workflow, saved)
    assert decision.status == "waiting"
    result = flow.kickoff(inputs={
        "workflow": workflow.model_dump(mode="json"), "job": data,
    })
    assert result.status == result.job.status == "waiting"
    assert result.job.outcome is None
    assert result.job.steps == saved.steps
    assert saved.status == "running"
    executor.assert_not_called()


# Test 26: Refuse an inconsistent decline that would hide later execution.

def test_decline_does_not_hide_executed_later_step(workflow, job_progress):
    data = job_progress.model_dump(mode="json")
    data["status"] = "running"
    data["steps"][0].update(
        status="completed", step_run_id=str(uuid4()), outcome="requires_review",
    )
    data["steps"][2].update(status="completed", step_run_id=str(uuid4()))
    saved = JobProgress.model_validate(data)
    flow = JobFlow()
    flow.state.workflow = workflow
    flow.state.job = saved
    flow.state.routing_decision = flow.determine_eligible_step(workflow, saved)
    flow.state.step_result = StepResult(status="completed", outcome="declined")
    with pytest.raises(ValueError, match="Cannot decline after executed step"):
        flow.commit_result()
    assert flow.state.job == saved
    assert saved.model_dump(mode="json") == data
