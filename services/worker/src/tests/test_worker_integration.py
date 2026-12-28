"""Exercise the polling loop with independent sessions on disposable PostgreSQL."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, call

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models.input_request import InputRequest
from backend_core.schemas.workflow import StepInput, StepResult
from config import WorkerConfig
from executors.step_executor import MISSING_INPUT
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from worker import Worker

from .test_job_attempt_integration import (
    _claim, _new_claim_case, _read_execution_rows, _seed_unclaimed_job, _validation_result,
)
from .test_job_resumption import _finish, _repair, _start


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Polling commits work and requires the disposable PostgreSQL cluster",
)

WORKER_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def build(monkeypatch, postgres_engine):
    monkeypatch.syspath_prepend(str(WORKER_ROOT))
    from src.app import build_worker

    def create(handlers, **kwargs):
        config = WorkerConfig(openai_api_key="", poll_batch_size=3)
        return build_worker(postgres_engine, config, handlers=handlers, **kwargs)

    return create


def _seed(engine, *, two_jobs=False, wait=False):
    # Each polling test can dispatch only its own synthetic Workflow.
    case = _new_claim_case(two_jobs=two_jobs)
    first, second = case.workflow.steps
    first.handler = f"validate_{case.suffix}"
    second.handler = f"quote_{case.suffix}"
    if wait:
        first.type = "input_request"
        first.inputs = [StepInput(key="answer", source="input_request", required=False)]
    with Session(engine) as session, session.begin():
        _seed_unclaimed_job(session, case)
    return case


def _rows(engine, case):
    with Session(engine) as session, session.begin():
        return _read_execution_rows(session, case.ticket_id)


def _registry(case, first, second):
    handlers = HandlerRegistry()
    handlers.register(case.workflow.steps[0].handler, first)
    handlers.register(case.workflow.steps[1].handler, second)
    return handlers


def test_later_sweep_discovers_successor_after_release(postgres_engine, build):
    case = _seed(postgres_engine, two_jobs=True)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, first, second))

    assert worker.poll_once()
    rows = _rows(postgres_engine, case)
    attempt, = rows["job_attempts"]
    assert attempt["job_id"] == case.job_id and attempt["status"] == "completed"
    assert rows["states"][-1]["data"]["jobs"][1]["status"] == "idle"

    assert worker.poll_once()
    done = _rows(postgres_engine, case)
    assert {a["job_id"] for a in done["job_attempts"]} == {case.job_id, case.next_job().job_id}
    assert all(a["status"] == "completed" for a in done["job_attempts"])
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == done
    assert first.call_count == second.call_count == 2


def test_later_sweep_resumes_only_after_response(postgres_engine, build):
    case = _seed(postgres_engine, wait=True)
    first = Mock(side_effect=[StepResult(status="waiting"), _validation_result()])
    second = Mock(return_value=StepResult(status="completed"))

    def answer(key, context):
        if context.wait_response_id is None:
            return MISSING_INPUT
        with Session(postgres_engine) as session:
            return session.get(InputRequest, context.wait_response_id).response_json[key]

    worker = build(_registry(case, first, second), input_resolvers={"input_request": answer})
    assert worker.poll_once()
    waiting = _rows(postgres_engine, case)
    assert waiting["job_attempts"][0]["status"] == "yielded"
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == waiting

    with Session(postgres_engine) as session, session.begin():
        session.add(InputRequest(
            step_run_id=waiting["step_runs"][0]["id"], question="Access?", status="responded",
            response_json={"answer": "Yes"}, responded_at=session.scalar(select(func.clock_timestamp())),
        ))
    assert worker.poll_once()
    assert first.call_args_list == [call({}), call({"answer": "Yes"})]
    second.assert_called_once_with({})
    attempts = _rows(postgres_engine, case)["job_attempts"]
    assert sorted((a["attempt_no"], a["status"]) for a in attempts) == [(1, "yielded"), (2, "completed")]


def test_resumes_after_repair_without_a_handler_for_a_completed_step(postgres_engine, build):
    case = _seed(postgres_engine)
    with Session(postgres_engine) as session, session.begin():
        _claim(session, case)
        _finish(session, case, _start(session, case, 2), _validation_result())
        _repair(session, case)

    second = Mock(return_value=StepResult(status="completed"))
    handlers = HandlerRegistry()
    handlers.register(case.workflow.steps[1].handler, second)
    assert build(handlers).poll_once()
    second.assert_called_once_with({})
    rows = _rows(postgres_engine, case)
    assert len(rows["step_runs"]) == 2
    assert sorted((a["attempt_no"], a["status"]) for a in rows["job_attempts"]) == [
        (1, "failed"), (2, "completed"),
    ]


@pytest.mark.parametrize("missing", ["later_handler", "resolver"])
def test_poll_does_not_claim_unsupported_work(postgres_engine, build, missing):
    case = _seed(postgres_engine, wait=missing == "resolver")
    handlers = HandlerRegistry()
    first = Mock(return_value=_validation_result())
    handlers.register(case.workflow.steps[0].handler, first)
    if missing == "resolver":
        handlers.register(case.workflow.steps[1].handler, Mock(return_value=StepResult(status="completed")))
    before = _rows(postgres_engine, case)
    assert build(handlers).poll_once()
    first.assert_not_called()
    assert _rows(postgres_engine, case) == before


def test_stop_from_handler_drains_attempt_before_exit(postgres_engine, build):
    case = _seed(postgres_engine, two_jobs=True)

    def request_stop(inputs):
        worker.stop()
        return _validation_result()

    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, request_stop, second))
    assert worker.poll_once()
    second.assert_called_once_with({})
    rows = _rows(postgres_engine, case)
    attempt, = rows["job_attempts"]
    assert attempt["status"] == "completed" and attempt["ended_at"] is not None
    assert rows["states"][-1]["data"]["jobs"][1]["status"] == "idle"


def test_two_pollers_discover_same_job_and_only_one_dispatches(postgres_engine):
    case = _seed(postgres_engine)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    ready = Barrier(2, timeout=15)

    class RacingManager(JobFlowManager):
        def run_job(self, **candidate):
            ready.wait()
            return super().run_job(**candidate)

    def sweep(number):
        config = WorkerConfig(openai_api_key="")
        manager = RacingManager(
            lambda: Session(postgres_engine), _registry(case, first, second),
            worker_id=f"poller-{number}", config=config,
        )
        return Worker(manager, config).poll_once()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(sweep, [1, 2])) == [True, True]
    first.assert_called_once_with({})
    second.assert_called_once_with({})
    attempt, = _rows(postgres_engine, case)["job_attempts"]
    assert attempt["status"] == "completed"


def test_once_command_uses_application_role_and_skips_unregistered_jobs(postgres_engine, monkeypatch):
    case = _seed(postgres_engine)
    before = _rows(postgres_engine, case)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", postgres_engine.url.render_as_string(hide_password=False))
    process = subprocess.run(
        [sys.executable, "-B", "-m", "src.app", "--once"], cwd=WORKER_ROOT,
        text=True, capture_output=True, timeout=45,
    )
    assert process.returncode == 0, process.stderr
    assert "No business handlers registered" in process.stderr
    assert postgres_engine.url.password not in process.stderr + process.stdout
    assert _rows(postgres_engine, case) == before
