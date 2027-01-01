import pytest

from uuid import uuid4
from unittest.mock import Mock

from backend_core.repositories.step_run import FinalisedStepRun
from backend_core.schemas.workflow import WorkflowDefinition
from backend_core.schemas.state import JobProgress, StateData

from flows.job_flow import JobFlow
from schemas import JobResult
from services.step_execution import StepExecutionService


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


# CrewAI execution uses only the progress loaded or returned after commit.


def _saved(job, status, *steps, outcome=None):
    data = job.model_dump(mode="json")
    data.update(status=status, outcome=outcome)
    for step, (step_status, step_outcome) in zip(data["steps"], steps):
        step.update(status=step_status, outcome=step_outcome,
                    step_run_id=None if step_status in ("idle", "skipped") else str(uuid4()))
    return JobProgress.model_validate(data)


def _committed(job, version):
    return FinalisedStepRun(version, StateData.model_validate({
        "ticket": {"id": str(uuid4()), "type": "quote", "status": "in_progress"},
        "jobs": [job.model_dump(mode="json")],
    }))


def _flow(workflow, job, version, *commits):
    execution = Mock(spec=StepExecutionService)
    execution.load_job.return_value = workflow, job, version
    execution.execute.side_effect = list(commits)
    return JobFlow(execution=execution), execution


def test_kickoff_requires_committed_claim(workflow, job_progress):
    with pytest.raises(ValueError, match="committed claim"):
        JobFlow().kickoff(inputs={"workflow": workflow, "job": job_progress})


@pytest.mark.parametrize("path", ["regular", "approved", "declined", "waiting", "failed"])
def test_flow_routes_each_committed_snapshot(workflow, job_progress, path):
    initial = _saved(job_progress, "running")
    outcome = "regular" if path == "regular" else "requires_review"
    first = _saved(initial, "running", ("completed", outcome))
    steps = ["assess_condition"]
    if path == "regular":
        first.steps[1].status = "skipped"
    commits = [_committed(first, 4)]
    if path != "regular":
        steps.append("owner_review")
        data = first.model_dump(mode="json")
        stopping = path in ("waiting", "failed")
        data["steps"][1].update(
            step_run_id=str(uuid4()), status=path if stopping else "completed",
            outcome=None if stopping else path,
        )
        if stopping:
            data["status"] = path
        elif path == "declined":
            data.update(status="completed", outcome="declined")
        commits.append(_committed(JobProgress.model_validate(data), 6))

    if path in ("regular", "approved"):
        steps.append("generate_quote")
        data = commits[-1].state_data.jobs[0].model_dump(mode="json")
        data["steps"][2].update(status="completed", step_run_id=str(uuid4()))
        data["status"] = "completed"
        commits.append(_committed(JobProgress.model_validate(data), commits[-1].state_version + 2))

    flow, execution = _flow(workflow, initial, 2, *commits)
    result = flow.kickoff()
    execution.load_job.assert_called_once_with()
    assert [(c.args[0].key, c.args[1]) for c in execution.execute.call_args_list] == list(
        zip(steps, [2, 4, 6])
    )
    assert isinstance(result, JobResult)
    assert result.status == (path if path in ("waiting", "failed") else "completed")
    assert result.job.outcome == ("declined" if path == "declined" else None)
    assert result.state_version == flow.state.state_version == commits[-1].state_version
    assert result.job == flow.state.job == commits[-1].state_data.jobs[0]
    assert result.job is not flow.state.job
    assert all(s.status == "idle" for s in initial.steps)


@pytest.mark.parametrize("outcome,index", [("regular", 2), ("requires_review", 1)])
def test_flow_loads_latest_and_ignores_supplied_runtime_progress(workflow, job_progress, outcome, index):
    current = _saved(job_progress, "running", ("completed", outcome))
    if index == 2:
        current.steps[1].status = "skipped"
    data = current.model_dump(mode="json")
    data["status"] = "waiting"
    data["steps"][index].update(status="waiting", step_run_id=str(uuid4()))
    waiting = JobProgress.model_validate(data)
    flow, service = _flow(workflow, current, 12, _committed(waiting, 14))
    result = flow.kickoff(inputs={"job": job_progress.model_dump(mode="json"), "state_version": 1})
    service.execute.assert_called_once_with(workflow.steps[index], 12)
    assert result.job == waiting
    assert result.status == "waiting" and result.state_version == 14


@pytest.mark.parametrize("status,step_status,outcome,expected", [
    ("waiting", "waiting", None, "waiting"),
    ("failed", "failed", None, "failed"),
    ("completed", "completed", "declined", "completed"),
    ("running", "running", None, "recovery_required"),
    ("running", "waiting", None, "recovery_required"),
    ("running", "failed", None, "recovery_required"),
    ("running", "completed", "declined", "recovery_required"),
    ("completed", "running", None, "recovery_required"),
    ("failed", "waiting", None, "recovery_required"),
])
def test_flow_stops_without_redispatch_or_local_repair(workflow, job_progress, status, step_status,
                                                      outcome, expected):
    saved = _saved(job_progress, status, ("completed", "requires_review"), (step_status, outcome),
                   outcome=outcome if status == "completed" else None)
    before = saved.model_dump(mode="json")
    flow, execution = _flow(workflow, saved, 8)
    result = flow.kickoff()
    assert result.status == expected
    assert result.job.model_dump(mode="json") == saved.model_dump(mode="json") == before
    assert result.state_version == 8
    execution.execute.assert_not_called()


def test_completed_job_not_executed_again(workflow, job_progress):
    saved = _saved(job_progress, "completed", ("completed", "regular"), ("skipped", None), ("completed", None))
    flow, execution = _flow(workflow, saved, 6)
    result = flow.kickoff()
    assert result.job == saved and result.status == "completed"
    execution.execute.assert_not_called()


def test_legacy_pinned_approval_outcome(workflow, job_progress):
    definition = workflow.model_dump(mode="json")
    transitions = definition["steps"][1]["transitions"]
    transitions["rejected"] = transitions.pop("declined")
    pinned = WorkflowDefinition.model_validate(definition)
    saved = _saved(job_progress, "completed", ("completed", "requires_review"),
                   ("completed", "rejected"), outcome="declined")
    flow, execution = _flow(pinned, saved, 6)
    with pytest.raises(ValueError, match="missing or unknown outcome"):
        flow.resolve_transition(pinned, "owner_review", "declined")
    assert flow.resolve_transition(pinned, "owner_review", "rejected") == "$declined"
    result = flow.kickoff()
    assert result.status == "completed" and result.job.outcome == "declined"
    assert result.job.steps[1].outcome == "rejected"
    execution.execute.assert_not_called()


@pytest.mark.parametrize("fault", ["wrong_job", "wrong_workflow", "stale_version", "error"])
def test_invalid_or_uncommitted_progress_never_advances(workflow, job_progress, fault):
    job = _saved(job_progress, "running")
    updated = _saved(job, "running", ("completed", "requires_review"))
    if fault == "wrong_job":
        updated.id = uuid4()
    if fault == "wrong_workflow":
        updated.workflow_id = uuid4()
    committed = _committed(updated, 2 if fault == "stale_version" else 4)
    flow, execution = _flow(workflow, job, 2, committed)
    if fault == "error":
        execution.execute.side_effect = RuntimeError("unconfirmed commit")
    with pytest.raises((ValueError, RuntimeError), match="Invalid committed Job progress|unconfirmed commit"):
        flow.kickoff()
    execution.execute.assert_called_once_with(workflow.steps[0], 2)
    assert flow.state.job == job and flow.state.state_version == 2
