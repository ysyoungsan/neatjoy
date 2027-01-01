from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.job_output import JobOutputRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepDefinition, StepResult


@pytest.fixture
def output_case():
    ticket_id, earlier_id, job_id, run_id, attempt_id = (
        uuid4() for _ in range(5)
    )
    step = StepDefinition.model_validate({
        "key": "customer_approval",
        "type": "approval",
        "handler": "request_quote_approval",
        "transitions": {"approved": "$next", "declined": "$declined"},
        "outputs": [
            {"key": "approval", "type": "reference", "entity": "Approval"},
            {"key": "assessment", "type": "value", "required": False},
            {"key": "quote_file", "type": "file", "required": False},
        ],
    })
    state = StateData.model_validate({
        "ticket": {"id": str(ticket_id), "type": "booking", "status": "in_progress"},
        "jobs": [
            {"id": str(earlier_id), "workflow_id": str(uuid4()), "status": "completed",
             "steps": [{"key": "previous_step", "status": "completed", "step_run_id": str(uuid4())}]},
            {"id": str(job_id), "workflow_id": str(uuid4()), "status": "running",
             "steps": [
                 {"key": "generate_quote", "status": "completed", "step_run_id": str(uuid4())},
                 {"key": step.key, "status": "running", "step_run_id": str(run_id)},
             ]},
        ],
        "outputs": {"previous_output": str(uuid4())},
    })
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    run = SimpleNamespace(
        id=run_id, job_attempt_id=attempt_id, step_key=step.key,
        status="completed", outcome="approved", ended_at=now,
    )
    result = StepResult(
        status="completed", outcome="approved",
        outputs={"approval": {"entity": "Approval", "id": str(uuid4())}},
    )
    # Mimics the validated result from _stage_step_run_finalisation().
    staged = SimpleNamespace(
        state_data=state, job_index=1, step_index=1,
        step_definition=step, step_run=run, result=result,
    )
    session = Mock(spec=Session)
    session.in_transaction.return_value = True
    records = {}
    session.get.side_effect = lambda cls, record_id, **kw: records.get((cls, record_id))
    created = []
    session.add_all.side_effect = created.extend

    def flush():
        for output in created:
            if output.id is None:
                output.id = uuid4()

    session.flush.side_effect = flush
    return SimpleNamespace(
        repository=JobOutputRepository(session), session=session,
        staged=staged, records=records, created=created,
        ticket_id=ticket_id, earlier_id=earlier_id, job_id=job_id,
        now=now,
    )


def set_result(case, status, outputs):
    outcome = "approved" if status == "completed" else None
    case.staged.result = StepResult(status=status, outcome=outcome, outputs=outputs)
    case.staged.step_run.status = {"completed": "completed", "waiting": "yielded", "failed": "failed"}[status]
    case.staged.step_run.outcome = outcome


def previous_output(case, *, key="approval", value=None, owner_id=None,
                    producer_key="customer_approval", producer_status="yielded"):
    owner_id = case.job_id if owner_id is None else owner_id
    value = deepcopy(case.staged.result.outputs[key]) if value is None else value
    producer = SimpleNamespace(
        id=uuid4(), job_attempt_id=uuid4(), step_key=producer_key,
        status=producer_status, ended_at=case.now,
    )
    attempt = SimpleNamespace(id=producer.job_attempt_id, job_id=owner_id)
    owner = SimpleNamespace(id=owner_id, ticket_id=case.ticket_id)
    output = SimpleNamespace(
        id=uuid4(), job_id=owner_id, produced_by_step_run_id=producer.id,
        key=key, type="reference" if key == "approval" else "value", value_json=value,
    )
    case.records.update({
        (JobOutput, output.id): output,
        (Job, owner.id): owner,
        (StepRun, producer.id): producer,
        (JobAttempt, attempt.id): attempt,
    })
    data = case.staged.state_data.model_dump(mode="json")
    data["outputs"][key] = str(output.id)
    case.staged.state_data = StateData.model_validate(data)
    return SimpleNamespace(output=output, producer=producer, attempt=attempt, owner=owner)


def assert_rejected(case, error_type, message):
    saved_state = case.staged.state_data.model_dump(mode="json")
    with pytest.raises(error_type, match=message):
        case.repository.stage_outputs(case.staged)
    assert case.staged.state_data.model_dump(mode="json") == saved_state
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 1: Multiple new outputs, all three types.
def test_create_outputs(output_case):
    case = output_case
    outputs = dict(case.staged.result.outputs)
    outputs.update(assessment={"condition": "regular"}, quote_file={"bucket": "quotes", "path": "quote.pdf"})
    set_result(case, "completed", outputs)
    saved_state = case.staged.state_data.model_dump(mode="json")
    selected = case.repository.stage_outputs(case.staged)
    assert set(selected) == set(outputs)
    assert len(case.created) == 3
    by_key = {output.key: output for output in case.created}
    for key, expected_type in (("approval", "reference"), ("assessment", "value"), ("quote_file", "file")):
        output = by_key[key]
        assert output.id == selected[key]
        assert output.job_id == case.job_id
        assert output.produced_by_step_run_id == case.staged.step_run.id
        assert output.type == expected_type
        assert output.value_json == outputs[key]
        assert output.value_json is not outputs[key]
    assert len(set(selected.values())) == 3
    assert case.staged.state_data.model_dump(mode="json") == saved_state
    case.session.add_all.assert_called_once()
    case.session.flush.assert_called_once()
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()


# Test 2: Waiting Step may publish a partial result.
def test_waiting_outputs(output_case):
    case = output_case
    set_result(case, "waiting", {"assessment": {"condition": "regular"}})
    assert set(case.repository.stage_outputs(case.staged)) == {"assessment"}
    assert len(case.created) == 1


# Test 3: No new outputs on waiting or failed Steps.
@pytest.mark.parametrize("status", ["waiting", "failed"])
def test_empty_outputs(output_case, status):
    case = output_case
    set_result(case, status, {})
    assert case.repository.stage_outputs(case.staged) == {}
    case.session.get.assert_not_called()
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()


# Test 4: Reuse existing Approval on resume, preserving original producer.
def test_reuse_yielded_output(output_case):
    case = output_case
    prior = previous_output(case)
    original = deepcopy(vars(prior.output))
    selected = case.repository.stage_outputs(case.staged)
    assert selected == {"approval": prior.output.id}
    assert vars(prior.output) == original
    assert prior.output.produced_by_step_run_id == prior.producer.id
    case.session.add_all.assert_not_called()
    case.session.flush.assert_not_called()
    case.session.commit.assert_not_called()


# Test 5: A changed reference creates a new row.
def test_changed_output(output_case):
    case = output_case
    prior = previous_output(case, value={"entity": "Approval", "id": str(uuid4())})
    original = deepcopy(vars(prior.output))
    selected = case.repository.stage_outputs(case.staged)
    assert selected["approval"] != prior.output.id
    assert vars(prior.output) == original
    assert case.created[0].produced_by_step_run_id == case.staged.step_run.id
    assert case.created[0].id == selected["approval"]


# Test 6: A different Step or Job creates a new output even with the same value.
@pytest.mark.parametrize("earlier_job", [False, True])
def test_different_producer(output_case, earlier_job):
    case = output_case
    prior = previous_output(
        case, owner_id=case.earlier_id if earlier_job else case.job_id,
        producer_key="previous_step" if earlier_job else "generate_quote",
        producer_status="completed",
    )
    selected = case.repository.stage_outputs(case.staged)
    assert selected["approval"] != prior.output.id
    assert len(case.created) == 1


# Test 7: JSON object order is irrelevant to reuse, but true and 1 differ.
@pytest.mark.parametrize(
    "previous, current, reused",
    [({"a": 1, "b": 2}, {"b": 2, "a": 1}, True), (True, 1, False)],
)
def test_json_value_identity(output_case, previous, current, reused):
    case = output_case
    set_result(case, "waiting", {"assessment": current})
    prior = previous_output(case, key="assessment", value=previous)
    selected = case.repository.stage_outputs(case.staged)
    assert (selected["assessment"] == prior.output.id) is reused
    assert len(case.created) == (0 if reused else 1)


# Test 8: Required/declared output validation and failed-step rule.
@pytest.mark.parametrize(
    "status, outputs, message",
    [
        ("completed", {}, "Required output is missing"),
        ("waiting", {"unknown": 1}, "Undeclared output"),
        ("failed", {"assessment": 1}, "Failed steps cannot produce outputs"),
    ],
)
def test_invalid_output_contract(output_case, status, outputs, message):
    case = output_case
    set_result(case, status, outputs)
    assert_rejected(case, ValueError, message)


# Test 9: Reject malformed data before adding JobOutput rows.
@pytest.mark.parametrize(
    "key, value, message",
    [
        ("assessment", object(), "JSON-compatible"),
        ("assessment", float("nan"), "JSON-compatible"),
        ("approval", {"entity": "Approval", "id": "invalid"}, "invalid reference output"),
        ("quote_file", {"bucket": "quotes"}, "invalid file output"),
    ],
)
def test_invalid_output_payload(output_case, key, value, message):
    case = output_case
    set_result(case, "waiting", {key: value})
    assert_rejected(case, ValueError, message)


# Test 10: Reject a broken or out-of-scope selected output.
@pytest.mark.parametrize(
    "problem, error_type, message",
    [
        ("missing", LookupError, "JobOutput not found"),
        ("wrong_id", ValueError, "ID or key mismatch"),
        ("wrong_key", ValueError, "ID or key mismatch"),
        ("wrong_job", ValueError, "does not belong"),
        ("wrong_ticket", ValueError, "Ticket ownership mismatch"),
        ("missing_producer", ValueError, "Invalid JobOutput producing StepRun"),
        ("invalid_producer", ValueError, "Invalid JobOutput producing StepRun"),
        ("wrong_producer_job", ValueError, "producer Job mismatch"),
        ("current_producer", ValueError, "already points to current StepRun"),
    ],
)
def test_invalid_selected_output(output_case, problem, error_type, message):
    case = output_case
    prior = previous_output(case)
    if problem == "missing":
        del case.records[(JobOutput, prior.output.id)]
    elif problem == "wrong_id":
        prior.output.id = uuid4()
    elif problem == "wrong_key":
        prior.output.key = "wrong"
    elif problem == "wrong_job":
        prior.output.job_id = uuid4()
    elif problem == "wrong_ticket":
        prior.owner.ticket_id = uuid4()
    elif problem == "missing_producer":
        del case.records[(StepRun, prior.producer.id)]
    elif problem == "invalid_producer":
        prior.producer.status = "failed"
    elif problem == "wrong_producer_job":
        prior.attempt.job_id = uuid4()
    elif problem == "current_producer":
        prior.output.produced_by_step_run_id = case.staged.step_run.id
    assert_rejected(case, error_type, message)


# Test 11: No independent transaction.
def test_active_transaction_required(output_case):
    case = output_case
    case.session.in_transaction.return_value = False
    assert_rejected(case, RuntimeError, "An active transaction is required")


# Test 12: Stage must refer to the same StepRun as State.
def test_staged_step_run_mismatch(output_case):
    case = output_case
    case.staged.step_run.id = uuid4()
    assert_rejected(case, ValueError, "Invalid staged StepRun")


@pytest.mark.parametrize("reuse_existing", [False, True], ids=["new_output", "reuse_yielded_output"])
def test_declined_approval_can_publish_output(output_case, reuse_existing):
    case = output_case
    # A business decline is still a completed execution; all declared
    # output requirements and producer provenance rules remain in force.
    case.staged.result = StepResult(
        status="completed", outcome="declined",
        outputs=case.staged.result.outputs,
    )
    case.staged.step_run.outcome = "declined"
    prior = previous_output(case) if reuse_existing else None
    saved_state = case.staged.state_data.model_dump(mode="json")

    selected = case.repository.stage_outputs(case.staged)

    if reuse_existing:
        assert selected == {"approval": prior.output.id}
        assert prior.output.produced_by_step_run_id == prior.producer.id
        case.session.add_all.assert_not_called()
        case.session.flush.assert_not_called()
    else:
        assert len(case.created) == 1
        output = case.created[0]
        assert selected == {"approval": output.id}
        assert output.produced_by_step_run_id == case.staged.step_run.id
        assert output.value_json == case.staged.result.outputs["approval"]
        case.session.add_all.assert_called_once()
        case.session.flush.assert_called_once()

    assert case.staged.state_data.model_dump(mode="json") == saved_state
    case.session.commit.assert_not_called()
    case.session.rollback.assert_not_called()
